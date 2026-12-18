"""Print station — LAN web UI for the Bambu P2S.

Monitor (status, cameras, pause/resume/stop/light, skip part) and Settings. Prints are sliced and sent from tools/bambu.
Control commands need the printer in LAN + Developer mode; pass the code:
    P2S_ACCESS_CODE=<lan code> python3 station.py
then open http://<this-box>:8078/ on the LAN. Port 8079 (localhost only) is the remote listener for
the web-server tunnel: everything arriving there is treated as remote (see remote/printer_remote.py).
Site settings (printer IP, paths, remote hosts) come from config.toml; see tools/bambu/siteconf.py.

A single long-lived MQTT client keeps the latest report in memory, so the page polls a
local endpoint and never waits on the printer.
"""
import json, os, sys, threading, time
import urllib.request
from urllib.parse import quote, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools", "bambu"))
import p2s  # noqa: E402
import siteconf  # noqa: E402
from job_alerts import JobAlerts
from purge_bin import PurgeBin
from prime_check import PrimeCheck
from filament import Inventory
from status_cache import StatusCache
from link_policy import LinkPolicy
from camera_relay import CameraHub, FFmpegReader, MjpegReader, WebcamReader
import parts as plate_parts
from stick_cleanup import StickCleanup
import settings as site_settings

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "remote"))
import printer_remote  # noqa: E402

from flask import Flask, jsonify, request, Response  # noqa: E402

PORT = siteconf.get("port")
REMOTE_PORT = siteconf.get("remote_port")   # tunnel target; always remote

# ---- live printer state, kept fresh by one persistent MQTT client -------------------------

_state = {"print": {}, "connected": False, "error": None, "updated": 0.0, "ams_updated": 0.0}
_conn = {"c": None, "sn": None}   # live MQTT client, so a send can ask for a fresh report
_lock = threading.Lock()
_reconnect = threading.Event()   # set to force the MQTT loop to drop and reconnect (e.g. new LAN code)
_link = LinkPolicy()




def _publish_ntfy(topic, msg, pri):
    req = urllib.request.Request("https://ntfy.sh/" + quote(topic, safe=""), data=msg.encode(),
                                 headers={"Title": "Printer", "Priority": str(pri)})
    with urllib.request.urlopen(req, timeout=15) as response:
        response.read()


def _ntfy_topic():
    try:
        with open(siteconf.path("ntfy_topic_file")) as file:
            return file.read().strip()
    except OSError:
        return ""


def _publish_notify_url(url, msg, pri, actions=()):
    """POST the alert as JSON (title, text, priority, sender, actions) to your own notification service."""
    body = json.dumps({"title": "Printer", "text": msg, "priority": pri, "sender": "print-station",
                       "actions": list(actions)}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as response:
        response.read()


def _publish_alert(msg, pri, actions=()):
    """notify_url first when set; ntfy.sh if it is unset or fails. Raises if no route worked."""
    url, topic = siteconf.get("notify_url"), _ntfy_topic()
    if not url and not topic:
        raise ValueError("Save your ntfy topic first.")
    if url:
        try:
            return _publish_notify_url(url, msg, pri, actions)
        except Exception as e:
            print("notify_url failed:", type(e).__name__, file=sys.stderr)
            if not topic:
                raise
    _publish_ntfy(topic, msg, pri)


def _ntfy(msg, pri=4, actions=()):
    """Phone alert: notify_url (siteconf) if set, else ntfy.sh with the topic from a private file (ntfy_topic_file)."""
    if not siteconf.get("phone_alerts"):
        return
    if not siteconf.get("notify_url") and not _ntfy_topic():
        return

    def send():
        try:
            _publish_alert(msg, pri, actions)
        except Exception as e:
            print("phone alert failed:", type(e).__name__, file=sys.stderr)
    threading.Thread(target=send, daemon=True).start()


_job_alerts = JobAlerts(_ntfy, stall_min=siteconf.get("stall_minutes"), on_start=siteconf.get("alert_on_start"))
# Buttons a notify_url service can show (POSTs to this station on loopback).
_purge_url = "http://127.0.0.1:%d/api/purge-bin/emptied" % int(siteconf.get("port"))
def _prime_failed(job):
    ok, _ = _control("pause")
    _ntfy("%s: no prime line seen at the start; %s. Check the nozzle and filament."
          % (job.get("name") or "print", "paused" if ok else "PAUSE FAILED"), 5)


# Prime-line check: frames around the load line, scored; pauses only in mode "pause" (camera via the shared reader).
_prime_check = PrimeCheck(os.path.join(siteconf.path("state_dir"), "prime_check"),
                          lambda: _cameras.frame(timeout=20), mode=siteconf.get("prime_check"),
                          roi=tuple(siteconf.get("prime_check_roi")),
                          threshold=float(siteconf.get("prime_check_threshold")), on_fail=_prime_failed)
_purge_bin = PurgeBin(os.path.join(siteconf.path("state_dir"), "purge_bin.json"), _ntfy,
                      start_g=float(siteconf.get("purge_start_g")), change_g=float(siteconf.get("purge_change_g")),
                      capacity_g=float(siteconf.get("purge_bin_capacity_g")),
                      actions=[{"label": "Emptied", "kind": "post", "url": _purge_url},
                               {"label": "Emptied, it was full", "kind": "post", "url": _purge_url + "?full=1"}])


def _job_alert_ticker():
    while True:
        time.sleep(30)
        try:
            _job_alerts.tick()
            if _link.lost(time.time()):
                _ntfy("Lost contact with the printer during a print; still trying to reconnect.")
        except Exception as e:
            print("job alert tick failed:", e, file=sys.stderr)


threading.Thread(target=_job_alert_ticker, daemon=True).start()
_mobile_status = StatusCache()


_replies = {}   # sequence_id -> (event, reply dict) for commands awaiting the printer's answer


def _deliver_reply(d):
    for sect in ("print", "system"):
        s = d.get(sect) or {}
        waiter = _replies.get(str(s.get("sequence_id"))) if "result" in s else None
        if waiter:
            waiter[1].update({"command": s.get("command"), "result": s.get("result")})
            waiter[0].set()


def _on_message(c, u, m):
    try:
        d = json.loads(m.payload)
        _deliver_reply(d)
        p = d.get("print", {})
    except Exception:
        return
    if not p:
        return
    _link.observe(p, time.time())
    with _lock:
        _state["print"].update(p)        # reports are incremental; merge
        _state["updated"] = time.time()
        if "ams" in p:
            _state["ams_updated"] = _state["updated"]
    # Monitor consumes raw reports, never stale fields from the merged UI snapshot.
    _mobile_status.observe(p)
    _job_alerts.observe(p)
    _purge_bin.observe(p)
    try:
        _filament.observe(p)
    except Exception as e:                  # never let the inventory disturb report handling
        print("filament inventory failed:", e, file=sys.stderr)
    try:
        _prime_check.observe(p)
    except Exception as e:                  # never let the check disturb report handling
        print("prime check failed:", e, file=sys.stderr)
    _stick_cleanup.observe(p)


def _set_link(up):
    _mobile_status.connection(up)
    with _lock:
        _state["connected"] = up


def _mqtt_loop():
    """Stay connected and subscribed. Ask for reports only during a job or when a viewer wants fresh
    data (LinkPolicy); reconnect if a job's reports stop, on a dropped link, or on request (new LAN code)."""
    delay = 5   # failed connects back off 5, 10, 20, then 60 s: each attempt is one more TLS session on the printer
    while True:
        c = None
        try:
            c, sn = p2s.connect(_on_message, on_up=lambda: _set_link(True), on_down=lambda: _set_link(False))
            delay = 5
            c.loop_start()
            _conn.update(c=c, sn=sn)
            _set_link(True)
            with _lock:
                _state["error"] = None
            _link.connected(time.time())
            p2s.request(c, sn, {"pushing": {"sequence_id": "0", "command": "pushall"}})
            while True:
                if _reconnect.wait(2):
                    _reconnect.clear()
                    break
                now = time.time()
                if _link.stale(now):
                    print("printer reports stopped during a job; reconnecting", file=sys.stderr)
                    break
                if _link.poll_due(now):
                    p2s.request(c, sn, {"pushing": {"sequence_id": "0", "command": "pushall"}})
                    _link.polled(now)
        except Exception as e:
            _conn.update(c=None, sn=None)
            _mobile_status.connection(False)
            with _lock:
                _state["connected"], _state["error"] = False, str(e)
            time.sleep(delay)  # access code may have changed on a mode switch; retry
            delay = 60 if delay >= 20 else delay * 2
        finally:
            _mobile_status.connection(False)
            try:
                if c:
                    c.loop_stop(); c.disconnect()
            except Exception:
                pass


def _send_command(payload, wait=5):
    """Publish one command on the station's live connection; return the printer's reply ({} if none).
    No second connection: the printer copes badly with many."""
    c, sn = _conn["c"], _conn["sn"]
    if not c:
        return {}
    reply = {}
    done = threading.Event()
    seq = p2s.sequence_id()
    next(iter(payload.values()))["sequence_id"] = seq
    _replies[seq] = (done, reply)
    try:
        p2s.request(c, sn, payload)
        done.wait(wait)
    finally:
        _replies.pop(seq, None)
    return reply


def _control(cmd):
    """Send one control command; return (ok, reply)."""
    payloads = {
        "stop":   {"print": {"command": "stop", "param": ""}},
        "pause":  {"print": {"command": "pause", "param": ""}},
        "resume": {"print": {"command": "resume", "param": ""}},
        "light_on":  {"system": {"command": "ledctrl", "led_node": "chamber_light", "led_mode": "on",
                                 "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}},
        "light_off": {"system": {"command": "ledctrl", "led_node": "chamber_light", "led_mode": "off",
                                 "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}},
    }
    if cmd not in payloads:
        return False, {"error": "unknown command"}
    if not (_conn["c"] and _state["connected"]):
        return False, {"error": "printer not connected; the station is still trying"}
    reply = _send_command(payloads[cmd])
    if not reply:
        return False, {"error": "no acknowledgement (printer may be in cloud mode; control needs LAN + Developer)"}
    return (reply.get("result") or "").upper() == "SUCCESS", reply


# ---- camera: RTSP-over-TLS (port 322, LAN + Developer mode) relayed to the browser as MJPEG ----

def _cam_cmd(width=None, fps=10):
    """width None keeps the native 1080p."""
    url = "rtsps://bblp:%s@%s:%d/streaming/live/1" % (quote(p2s.code(), safe=""), siteconf.get("printer_ip"), p2s.CAM_PORT)
    scale = ["-vf", "scale=%d:-2" % width] if width else []
    return ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "5000000", "-i", url] + scale + [
            "-r", str(fps), "-q:v", "6",
            "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]


def _log_redacted(pipe):
    """ffmpeg errors to the journal, with the access code (part of the camera URL) masked."""
    for line in iter(pipe.readline, b""):
        text = line.decode("utf-8", "replace").rstrip()
        code = p2s.code()
        print("camera:", text.replace(code, "***").replace(quote(code, safe=""), "***") if code else text, file=sys.stderr, flush=True)


# One reader serves every viewer at the local page's rate; remote and mobile viewers take 1 fps from it.
def _webcam_reader():
    url = siteconf.get("webcam_url")
    parsed = urlparse(url)
    if url and url != siteconf.DEFAULTS["webcam_url"][0] and parsed.path in ("", "/") and not parsed.query:
        return WebcamReader(url.rstrip("/"))
    return MjpegReader("" if url == siteconf.DEFAULTS["webcam_url"][0] else url)


_cameras = CameraHub({
    "bambu": lambda: FFmpegReader(_cam_cmd(siteconf.get("camera_width")), log=_log_redacted),
    "webcam": _webcam_reader,
})

_mobile_push = None
_mobile_devices = None
if siteconf.get("mobile_enabled"):
    from mobile.auth import Devices
    from mobile.push import PushService
    _mobile_devices = Devices()
    _mobile_push = PushService(_mobile_devices, origin=siteconf.get("mobile_origin"))



# ---- web ----------------------------------------------------------------------------------

app = Flask(__name__)

# ---- remote access (<server>/printer/, switched by remote/printer_remote.py) ----------------
# The droplet's Apache checks the IP allowlist and password and sets X-Print-Remote. Remote
# viewers get monitor + pause/resume/stop/skip part/light only; everything else stays LAN-only.
REMOTE_OK = {("GET", "/"), ("GET", "/cam.mjpeg"), ("GET", "/api/camera-health"), ("GET", "/api/status"), ("GET", "/api/remote"),
             ("POST", "/api/remote/extend"), ("POST", "/api/control/pause"), ("POST", "/api/control/resume"),
             ("POST", "/api/control/stop"), ("POST", "/api/skip"), ("POST", "/api/control/light_on"), ("POST", "/api/control/light_off")}


def _is_remote():
    # The tunnel lands on REMOTE_PORT, so anything there is remote whatever headers it carries
    # (a process on the droplet can reach the tunnel without going through Apache).
    return request.environ.get("SERVER_PORT") == str(REMOTE_PORT) or request.headers.get("X-Print-Remote") == "1"


@app.before_request
def _same_origin_only():
    """Refuse posts from other sites' pages (a browser on the LAN can be made to post here).
    Browsers send Origin on cross-site posts; scripts and curl send none."""
    origin = request.headers.get("Origin")
    if request.method != "POST" or not origin:
        return None
    hosts = {request.host, request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()}
    if urlparse(origin).netloc not in hosts:
        return jsonify({"ok": False, "error": "cross-site request refused"}), 403
    return None


@app.before_request
def _remote_gate():
    if not _is_remote():
        return None
    if not printer_remote.is_on():
        return jsonify({"ok": False, "error": "remote access is off"}), 403
    # Apache appends the real client IP last; re-check it against the allowlist.
    client = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
    allowed = printer_remote.allowed_ips()
    if "any" not in allowed and client not in allowed:
        return jsonify({"ok": False, "error": "address not allowed"}), 403
    if (request.method, request.path) not in REMOTE_OK:
        return jsonify({"ok": False, "error": "not available remotely"}), 403
    return None


@app.get("/api/remote")
def api_remote():
    return jsonify({"remote": _is_remote(), "expires": printer_remote.expires()})


@app.post("/api/remote/extend")
def api_remote_extend():
    try:
        return jsonify({"ok": True, "expires": printer_remote.extend(1)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502


@app.get("/cam.mjpeg")
def cam_mjpeg():
    """?src=bambu (printer camera, default) or webcam. Remote viewers get one full-size frame a second."""
    import uuid
    source = request.args.get("src", "bambu")
    if source not in ("bambu", "webcam"):
        return jsonify(error="Unknown camera"), 400
    owner = "desktop-" + uuid.uuid4().hex
    try:
        key = _cameras.acquire(owner, source)
    except ValueError:
        return jsonify(error="Too many viewers"), 429
    gen = _cameras.frames(key, owner, fps=1 if _is_remote() else (10 if source == "bambu" else 5), auto_renew=True)
    return Response(gen, mimetype="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/snapshot")
def api_snapshot():
    """Raw job and AMS fields with their observation times, for the droplet's JSON status (LAN only:
    not in REMOTE_OK). The publisher reads this instead of opening its own printer connection."""
    keys = ("gcode_state", "mc_percent", "mc_remaining_time", "layer_num", "total_layer_num")
    with _lock:
        p = _state["print"]
        live = _state["connected"]
        return jsonify({"connected": live, "values": {k: p.get(k) for k in keys},
                        "ams": (p.get("ams") or {}).get("ams") or [],
                        "observed": _state["updated"] or None, "ams_observed": _state["ams_updated"] or None})


@app.get("/api/camera-frame")
def api_camera_frame():
    """One fresh printer-camera JPEG from the shared reader, for tools/bambu/cam.py (LAN only: not in
    REMOTE_OK). The printer camera takes one connection; a tool opening its own drops every viewer."""
    try:
        return Response(_cameras.frame(timeout=150), mimetype="image/jpeg")
    except TimeoutError as e:
        return jsonify(error=str(e)), 504


@app.get("/api/camera-health")
def api_camera_health():
    return jsonify({src: _cameras.health(src) for src in ("bambu", "webcam")})


@app.post("/api/code")
def api_code():
    code = request.values.get("code") or (request.get_json(silent=True) or {}).get("code") or ""
    code = code.strip()
    if not code:
        return jsonify({"ok": False, "error": "empty code"}), 400
    os.environ["P2S_ACCESS_CODE"] = code
    _reconnect.set()   # reconnect MQTT with the new code; camera uses it on next open
    return jsonify({"ok": True})


@app.get("/api/status")
def api_status():
    if request.args.get("refresh"):          # a person is looking (web page): fetch fresh data if it's old
        _link.demand(time.time())
    with _lock:
        p = dict(_state["print"])
        meta = {"connected": _state["connected"], "error": _state["error"],
                "age": round(time.time() - _state["updated"], 1) if _state["updated"] else None}
    ams = []
    for unit in (p.get("ams") or {}).get("ams", []):
        for t in unit.get("tray", []):
            col = (t.get("tray_color") or "")[:6]
            typ = t.get("tray_type") or ""
            sub = (t.get("tray_sub_brands") or "").strip()
            if sub:
                name = "Bambu " + sub                 # RFID-tagged spool, e.g. "Bambu PLA Matte"
            elif typ:
                name = "Generic " + typ               # untagged spool, only the material is known
            else:
                name = "empty"
            ams.append({"unit": unit.get("id"), "slot": t.get("id"), "type": typ or None,
                        "idx": t.get("tray_info_idx"), "name": name, "color": "#" + col if col else None,
                        "clear": p2s.tray_clear(t), "remain": t.get("remain")})
    stage = _mobile_status.snapshot()
    out = {
        "stage": stage["stage"], "stage_code": stage["stage_code"],
        "meta": meta,
        "state": p.get("gcode_state"), "file": p.get("subtask_name"),
        "percent": p.get("mc_percent"), "remaining": p.get("mc_remaining_time"),
        "layer": p.get("layer_num"), "total_layer": p.get("total_layer_num"),
        "nozzle": p.get("nozzle_temper"), "nozzle_target": p.get("nozzle_target_temper"),
        "bed": p.get("bed_temper"), "bed_target": p.get("bed_target_temper"),
        "nozzle_size": p.get("nozzle_diameter"), "sdcard": p.get("sdcard"),
        "usb_free_mb": _usb_free_mb(p), "recording": _recording_on(p),
        "lights": [l.get("mode") for l in (p.get("lights_report") or []) if l.get("node") == "chamber_light"],
        "print_error": p.get("print_error"), "speed": p.get("spd_lvl"), "ams": ams,
        "parts": _skip_view(p),
    }
    return jsonify(out)


SPEED_NAMES = {1: "Silent", 2: "Normal", 3: "Sport", 4: "Ludicrous"}


@app.post("/api/speed/<int:lvl>")
def api_speed(lvl):
    """Set print speed level (1 Silent, 2 Normal, 3 Sport, 4 Ludicrous); confirm via spd_lvl."""
    if lvl not in SPEED_NAMES:
        return jsonify({"ok": False, "error": "level must be 1-4"}), 400
    ok, spd = _set_speed(lvl)
    return jsonify({"ok": ok, "speed": spd}), (200 if ok else 502)


def _set_speed(lvl):
    """Set the level on the live connection, then confirm it from a fresh report."""
    if not _conn["c"]:
        return False, None
    _send_command({"print": {"command": "print_speed", "param": str(lvl)}}, wait=1.5)
    asked = time.time()
    p2s.request(_conn["c"], _conn["sn"], {"pushing": {"sequence_id": "0", "command": "pushall"}})
    deadline = asked + 3
    while time.time() < deadline:
        with _lock:
            spd, fresh = _state["print"].get("spd_lvl"), _state["updated"] > asked
        if fresh and spd == lvl:
            break
        time.sleep(0.2)
    return spd == lvl, spd


@app.post("/api/control/<cmd>")
def api_control(cmd):
    ok, reply = _control(cmd)
    return jsonify({"ok": ok, "reply": reply}), (200 if ok else 502)


# ---- skip part: the running job's parts, read once per job from its file on the USB stick ----
import ftps  # noqa: E402

SKIPPABLE_STATES = {"RUNNING", "PAUSE"}
PARTS_RETRY = 60   # seconds before retrying a failed fetch
_parts = {"key": None, "parts": None, "busy": False, "retry_at": 0.0}
_parts_lock = threading.Lock()
_ftps_lock = threading.Lock()   # one FTPS session at a time from this process
_stick_cleanup = StickCleanup(ftps.connect, _ftps_lock, options=lambda: {
    "timelapse": siteconf.get("delete_timelapse"), "max_age_days": int(siteconf.get("stick_max_age_days"))})


def _fetch_job_file(name):
    """The running job's print file, copied from the stick (for the filament inventory's grams)."""
    dest = os.path.join(WORK, "filament_job.gcode.3mf")
    os.makedirs(WORK, exist_ok=True)
    with _ftps_lock:
        ftps.download(name + ".gcode.3mf", dest, timeout=60)
    return dest


_filament = Inventory(os.path.join(siteconf.path("state_dir"), "filament.json"), _ntfy, _fetch_job_file,
                      "http://127.0.0.1:%d/api/filament/assign?slot=%%d&spool=%%d" % int(siteconf.get("port")))


def _job_key(p):
    return (p.get("task_id"), p.get("subtask_name"), plate_parts.plate_number(p.get("gcode_file")))


def _fetch_parts(key):
    _, name, plate = key
    dest = os.path.join(WORK, "running_job.gcode.3mf")
    result, retry_at = None, 0.0
    try:
        os.makedirs(WORK, exist_ok=True)
        with _ftps_lock:
            ftps.download(name + ".gcode.3mf", dest, timeout=60)
        result = plate_parts.read_parts(dest, plate) or []
    except Exception as e:
        print("skip part: can't read the job's parts:", type(e).__name__, e, file=sys.stderr, flush=True)
        retry_at = time.time() + PARTS_RETRY
    finally:
        try:
            os.remove(dest)
        except OSError:
            pass
    with _parts_lock:
        if _parts["key"] == key:
            _parts.update(parts=result, busy=False, retry_at=retry_at)


def _running_parts(p):
    """Parts of the running or paused job ([{id, name, bbox}]), or None while unknown or not printing."""
    if p.get("gcode_state") not in SKIPPABLE_STATES or not p.get("subtask_name"):
        return None
    key = _job_key(p)
    with _parts_lock:
        if _parts["key"] == key and (_parts["busy"] or _parts["parts"] is not None or time.time() < _parts["retry_at"]):
            return _parts["parts"]
        _parts.update(key=key, parts=None, busy=True, retry_at=0.0)
    threading.Thread(target=_fetch_parts, args=(key,), daemon=True).start()
    return None


def _skip_view(p):
    """Parts for the page, with skipped flags; None unless the job has two or more skippable parts."""
    parts = _running_parts(p)
    if not parts or len(parts) < 2:
        return None
    skipped = set(p.get("s_obj") or [])
    return [dict(x, skipped=x["id"] in skipped) for x in parts]


@app.post("/api/skip")
def api_skip():
    j = request.get_json(force=True, silent=True) or {}
    ids = j.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return jsonify({"ok": False, "error": "no parts chosen"}), 400
    with _lock:
        p = dict(_state["print"])
    view = _skip_view(p)
    if not view:
        return jsonify({"ok": False, "error": "no multi-part print running"}), 409
    live = {x["id"] for x in view if not x["skipped"]}
    ids = sorted(set(ids))
    if not set(ids) <= live:
        return jsonify({"ok": False, "error": "unknown or already skipped part"}), 400
    if set(ids) == live:
        return jsonify({"ok": False, "error": "that would skip every part left; use Stop instead"}), 400
    already = sorted(set(p.get("s_obj") or []))
    reply = _send_command({"print": {"command": "skip_objects", "obj_list": already + ids}})
    # The printer's skipped list (s_obj) is the proof; the command reply alone isn't.
    deadline = time.time() + 10
    while time.time() < deadline:
        if _conn["c"]:
            p2s.request(_conn["c"], _conn["sn"], {"pushing": {"sequence_id": "0", "command": "pushall"}})
        time.sleep(1.5)
        with _lock:
            now = set(_state["print"].get("s_obj") or [])
        if set(ids) <= now:
            return jsonify({"ok": True, "skipped": sorted(now), "reply": reply})
    err = "printer did not confirm the skip"
    if not reply:
        err += " (no acknowledgement; control needs LAN + Developer mode)"
    return jsonify({"ok": False, "error": err, "reply": reply}), 502


WORK = siteconf.path("work_dir")   # scratch space (the running job's file for skip part)


def _usb_free_mb(p):
    """Free space on the printer's USB stick (MB) from the camera report, or None if not reported."""
    try:
        return int((p.get("ipcam") or {})["tl_external_free_kb"]) // 1024
    except (KeyError, TypeError, ValueError):
        return None


def _recording_on(p):
    """The printer records every print to the USB stick's ipcamera folder; that fills the stick."""
    return (p.get("ipcam") or {}).get("ipcam_record") == "enable"


# ---- Settings tab (LAN only: not in REMOTE_OK, so the remote listener refuses these) ----
def _settings_view():
    fields = [{"key": k, "label": label, "type": "bool" if typ is bool else "int", "min": lo, "max": hi,
               "help": hlp, "value": siteconf.get(k)} for k, label, typ, lo, hi, hlp in site_settings.FIELDS if k != "phone_alerts"]
    return {"fields": fields, "remote": {"on": printer_remote.is_on(), "status": printer_remote.status()}}


def _printer_configured():
    if siteconf.get("printer_ip") == siteconf.DEFAULTS["printer_ip"][0]:
        return False
    try:
        return bool(p2s.serial() and p2s.code())
    except (OSError, AttributeError, IndexError):
        return False


@app.get("/api/purge-bin")
def api_purge_bin():
    return jsonify(_purge_bin.status())


# ---- filament inventory (LAN only: not in REMOTE_OK) ----
@app.get("/api/filament")
def api_filament():
    return jsonify(dict(_filament.status(), summary=_filament.summary()))


@app.get("/api/filament/summary")
def api_filament_summary():
    """Plain sentence for a voice assistant: ?material=PETG narrows it."""
    return jsonify(text=_filament.summary(request.args.get("material")))


@app.post("/api/filament/spools")
def api_filament_add():
    d = request.get_json(silent=True) or {}
    try:
        ids = _filament.add(str(d.get("brand", "")), str(d.get("material", "")), str(d.get("color", "")),
                            float(d.get("grams", 1000)), int(d.get("count", 1)), d.get("tag"))
    except (TypeError, ValueError) as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, ids=ids)


@app.post("/api/filament/spools/<int:sid>")
def api_filament_update(sid):
    d = request.get_json(silent=True) or {}
    try:
        s = _filament.update(sid, left_g=d.get("left_g"), gone=bool(d.get("gone")),
                             brand=d.get("brand"), color=d.get("color"))
    except (KeyError, TypeError, ValueError) as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, spool=s)


@app.post("/api/filament/assign")
def api_filament_assign():
    # JSON from the station page; the notices service presses from loopback with X-Via and query arguments.
    via_notices = (request.headers.get("X-Via") == "notices" and request.remote_addr in ("127.0.0.1", "::1")
                   and not _is_remote())
    if not via_notices and not request.is_json:
        return jsonify(ok=False, error="JSON required."), 400
    d = request.get_json(silent=True) or request.args
    try:
        msg = _filament.assign(int(d.get("slot")), int(d.get("spool")))
    except (TypeError, ValueError) as e:
        return jsonify(ok=False, error=str(e)), 400
    response = jsonify(ok=True, message=msg)
    response.headers["X-Result"] = msg
    return response


@app.post("/api/purge-bin/emptied")
def api_purge_bin_emptied():
    # A browser form can't send JSON cross-site; the notices service presses from loopback with X-Via.
    via_notices = (request.headers.get("X-Via") == "notices" and request.remote_addr in ("127.0.0.1", "::1")
                   and not _is_remote())
    if not via_notices and not request.is_json:
        return jsonify(ok=False, error="JSON required."), 400
    full = request.args.get("full") == "1" or bool((request.get_json(silent=True) or {}).get("full"))
    msg = _purge_bin.emptied(full)
    response = jsonify(ok=True, message=msg, status=_purge_bin.status())
    response.headers["X-Result"] = msg
    return response


@app.get("/api/setup")
def api_setup():
    camera = siteconf.get("webcam_url")
    data = {
        "configured": _printer_configured(),
        "printer_ip": siteconf.get("printer_ip") if siteconf.get("printer_ip") != siteconf.DEFAULTS["printer_ip"][0] else "",
        "printer_serial": siteconf.get("printer_serial"),
        "phone_alerts": siteconf.get("phone_alerts"),
        "topic": _ntfy_topic(),
        "webcam_url": camera if camera != siteconf.DEFAULTS["webcam_url"][0] else "",
    }
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/setup/<section>")
def api_setup_save(section):
    try:
        updates = site_settings.setup_values(section, request.get_json())
        if section == "phone":
            topic = updates.pop("topic", None)
            if topic is not None:
                site_settings.write_private(siteconf.path("ntfy_topic_file"), topic + "\n")
        site_settings.save(siteconf.config_file(), updates)
        siteconf.reload()
        if section == "printer":
            _reconnect.set()
        return jsonify(ok=True, configured=_printer_configured())
    except (ValueError, KeyError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except OSError:
        return jsonify(ok=False, error="Could not save settings. Check file permissions."), 500


@app.post("/api/setup-test/<section>")
def api_setup_test(section):
    request.get_json()  # Require JSON even though these actions use the saved settings.
    try:
        if section == "printer":
            with _lock:
                previous = _state["updated"]
            _link.demand(time.time())
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                with _lock:
                    if _state["connected"] and _state["updated"] > previous:
                        return jsonify(ok=True, message="Received a fresh printer report.")
                time.sleep(0.25)
            return jsonify(ok=False, error="No fresh printer report. Check the IP, serial and LAN access code."), 502
        if section == "phone":
            _publish_alert("Print Station test notification", 3)
        else:
            return jsonify(ok=False, error="Unknown test."), 404
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        return jsonify(ok=False, error="Test failed. Check the saved settings and try again."), 502
    return jsonify(ok=True, message="Test sent. Check your phone.")


@app.get("/api/settings")
def api_settings():
    return jsonify(_settings_view())


@app.post("/api/settings")
def api_settings_save():
    try:
        updates = site_settings.validate(request.get_json(force=True) or {})
        site_settings.save(siteconf.config_file(), updates)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    siteconf.reload()
    _job_alerts.stall = int(siteconf.get("stall_minutes")) * 60
    return jsonify({"ok": True, **_settings_view()})


@app.post("/api/settings/remote")
def api_settings_remote():
    action = (request.get_json(force=True) or {}).get("action")
    try:
        if action == "on":
            printer_remote.on(4)
        elif action == "allow":
            printer_remote.allow()
        elif action == "extend":
            printer_remote.extend(1)
        elif action == "off":
            printer_remote.off()
        else:
            return jsonify({"ok": False, "error": "unknown action"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), **_settings_view()}), 502
    return jsonify({"ok": True, **_settings_view()})


# ---- plate wear map (tools/bambu/platemap.py; LAN only: not in REMOTE_OK) ----

@app.get("/api/platemap")
def platemap_summary():
    import platemap, plateside
    db = platemap.connect()
    try:
        return jsonify(sides=platemap.summary(db), no_print={str(k): v for k, v in plateside.no_print().items()})
    finally:
        db.close()


@app.get("/api/platemap/<int:side>.png")
def platemap_png(side):
    import platemap
    if not 1 <= side <= 6:
        return jsonify(ok=False, error="plate sides are 1-6"), 404
    db = platemap.connect()
    try:
        return Response(platemap.png(db, side), mimetype="image/png", headers={"Cache-Control": "no-store"})
    finally:
        db.close()


@app.get("/")
def index():
    if _is_remote():
        page = PAGE.replace("<body>", '<body class="remote">', 1)
    elif not _printer_configured():
        page = PAGE.replace("<body>", '<body class="needs-setup">', 1)
        page = page.replace('data-tab="settings">Settings', 'data-tab="settings">Set up printer', 1)
    else:
        page = PAGE
    return Response(page, mimetype="text/html")


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Print station</title>
<style>
:root{--bg:#14171c;--card:#1d222b;--line:#2b323d;--fg:#e8edf3;--mut:#9aa6b4;--accent:#4a9eff;
      --run:#3ecf6b;--warn:#ffb020;--err:#ff5d5d}
*{box-sizing:border-box}body{margin:0;font:15px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{padding:12px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:16px}
h1{font-size:17px;margin:0;font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;background:var(--mut)}
.dot.on{background:var(--run)}.dot.off{background:var(--err)}
nav.tabs{display:flex;gap:6px}
.tab-btn{padding:7px 14px;font-size:14px;background:transparent;border:1px solid transparent;color:var(--mut)}
.tab-btn:hover{color:var(--fg);border-color:var(--line)}
.tab-btn.on{color:var(--fg);background:#2a3140;border-color:var(--line)}
#linktxt{margin-left:auto}
.statusbar{max-width:1200px;margin:16px auto 0;padding:0 16px}
main{max-width:1200px;margin:0 auto;padding:16px}
.panel.hidden{display:none}
.setgrid{display:grid;gap:16px;grid-template-columns:repeat(2,minmax(0,1fr));align-items:start;margin-bottom:16px}
.setrow{display:flex;align-items:center;gap:12px;padding:9px 0;border-bottom:1px solid var(--line)}
.setrow:last-child{border-bottom:0}.setrow label{flex:1}.setrow .muted{display:block;font-size:13px}
.setrow input[type=number]{width:80px;font:inherit;color:var(--fg);background:#2a3140;border:1px solid var(--line);border-radius:8px;padding:5px 8px}
.setrow input[type=checkbox]{width:20px;height:20px}
.setbtns{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.monitor{display:grid;gap:14px;align-items:start;grid-template-columns:minmax(0,1.7fr) minmax(300px,1fr)}
.monitor .right{display:flex;flex-direction:column;gap:14px}
@media(max-width:820px){.monitor{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.platemaps{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
.platemaps figure{margin:0}.platemaps img{width:100%;image-rendering:pixelated;border-radius:6px;display:block}
.platemaps figcaption{margin-top:6px}
@media(max-width:750px){.platemaps{grid-template-columns:repeat(2,minmax(0,1fr))}}
.job{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}
.state{font-size:22px;font-weight:650}.state.RUNNING{color:var(--run)}.state.FAILED{color:var(--err)}
.state.PAUSE{color:var(--warn)}
.file{color:var(--mut)}
.bar{height:10px;background:#11151b;border-radius:6px;overflow:hidden;margin:14px 0 6px}
.bar>i{display:block;height:100%;background:var(--accent);width:0;transition:width .4s}
.sub{display:flex;gap:20px;color:var(--mut);font-size:13px;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px}
.stat{background:#11151b;border-radius:9px;padding:10px 12px}
.stat .k{color:var(--mut);font-size:12px}.stat .v{font-size:17px;font-weight:600;margin-top:2px}
.slots{display:grid;gap:8px}
.slot{display:flex;align-items:center;gap:10px;font-size:13px}
.sw{width:16px;height:16px;border-radius:4px;border:1px solid #0006;flex:0 0 auto}
.sw.clear{background:repeating-conic-gradient(#ddd 0 25%,#888 0 50%) 0 0/8px 8px}
.btns{display:flex;gap:10px;flex-wrap:wrap}
button{font:inherit;color:var(--fg);background:#2a3140;border:1px solid var(--line);border-radius:9px;
       padding:10px 16px;cursor:pointer}
button:hover{border-color:var(--accent)}button:active{transform:translateY(1px)}
button.stop{background:#3a2024;border-color:#5a2a30}button.stop:hover{border-color:var(--err)}
button.lit{background:#3a3620;border-color:var(--warn);color:#ffd98a}
.seg{display:flex;gap:0;flex-wrap:wrap}
.seg button{border-radius:0;border-left-width:0;padding:8px 12px;font-size:13px;flex:1}
.seg button:first-child{border-radius:8px 0 0 8px;border-left-width:1px}
.seg button:last-child{border-radius:0 8px 8px 0}
.seg button.on{background:#8c96a3;border-color:#8c96a3;color:#14171c}
button:disabled{opacity:.4;cursor:default}
#partmap{width:100%;max-width:260px;display:block;margin:0 auto 10px;background:#11151b;border:1px solid var(--line);border-radius:8px}
#partmap rect{fill:#2a3140;stroke:var(--mut);stroke-width:1;cursor:pointer}
#partmap rect.sel{fill:#5a2a30;stroke:var(--err)}#partmap rect.gone{fill:none;stroke-dasharray:4 3;cursor:default}
#partmap text{fill:var(--fg);font-size:14px;text-anchor:middle;dominant-baseline:middle;pointer-events:none}
.part{display:flex;align-items:center;gap:8px;padding:4px 0}.part.gone{color:var(--mut);text-decoration:line-through}
.muted{color:var(--mut);font-size:13px}
.err{color:var(--err);font-size:13px}
.camhead{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.cambtns{display:flex;gap:8px}
.camhead button{padding:7px 14px;font-size:14px}
.camwrap{position:relative;background:#000;border-radius:9px;overflow:hidden;aspect-ratio:16/9}
.camwrap img{width:100%;display:block}
.camoff{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;text-align:center;
         padding:20px;color:var(--mut);font-size:13px}
select,input[type=text]{width:100%;font:inherit;color:var(--fg);background:#11151b;border:1px solid var(--line);
       border-radius:8px;padding:9px 10px}
select option{background:#c9d0d8;color:#11151b}select option:checked{background:#11151b;color:var(--fg)}
.warn{color:var(--warn);font-size:13px}.ok{color:var(--run);font-size:13px}
.remotebar{display:none;align-items:center;gap:12px;padding:8px 16px;background:#2b2414;border-bottom:1px solid var(--line)}
.remote .remotebar{display:flex}
.remote .lanonly{display:none!important}
.camhead .seg button{padding:7px 12px;flex:none}
.remotecams{display:none;gap:14px;grid-template-columns:1fr 1fr;margin-bottom:14px}
.remote .remotecams{display:grid}
@media(max-width:820px){.remotecams{grid-template-columns:1fr}}
.remote main,.remote .statusbar{max-width:none}
.remote .monitor{grid-template-columns:1fr}
.remote .monitor .cam{display:none}
.remote .monitor .right{flex-direction:row;flex-wrap:wrap}
.remote .monitor .right>.card{flex:1 1 300px}
.zoomable{cursor:zoom-in}
.zoom{position:fixed;inset:0;background:#000;z-index:50;display:none}
.zoom.on{display:block}
.zoom img{width:100%;height:100%;object-fit:contain;display:block;cursor:zoom-out}
.zoom .zbtns{position:absolute;top:12px;right:12px;display:flex;gap:8px}
 .needs-setup [data-tab="settings"]{background:var(--accent);color:#101923;font-weight:650}
table.fil{width:100%;border-collapse:collapse;font-size:14px}table.fil th{text-align:left;color:var(--mut);font-weight:500}
table.fil td,table.fil th{padding:5px 6px;border-bottom:1px solid var(--line)}table.fil input{width:70px}
.filadd{display:grid;grid-template-columns:2fr 1fr 2fr 1fr 1fr auto;gap:8px;margin-top:14px}
.setup-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:16px}
.setup-grid h2{font-size:17px;margin:0 0 12px}
.setup-grid form{display:grid;gap:9px}
.setup-grid label{display:grid;gap:4px}
.setup-grid label:has(input[type="checkbox"]){display:flex;align-items:center;gap:8px}
.setup-grid input:not([type="checkbox"]){box-sizing:border-box;width:100%;padding:8px;border:1px solid var(--line);border-radius:5px;background:var(--bg);color:var(--fg)}
.setup-grid details{margin:5px 0}
.setup-grid summary{cursor:pointer;color:var(--accent)}
.setup-grid output{display:block;min-height:1.4em}
.setup-grid img{width:100%;margin-top:8px}
@media(max-width:750px){.setup-grid,.setgrid{grid-template-columns:1fr}}
</style></head><body>
<header>
  <span class="dot" id="link"></span><h1>Print station</h1>
  <nav class="tabs">
    <button class="tab-btn on" data-tab="monitor">Monitor</button>
    <button class="tab-btn lanonly" data-tab="plates">Plates</button>
    <button class="tab-btn lanonly" data-tab="filament">Filament</button>
    <button class="tab-btn lanonly" data-tab="settings">Settings</button>
  </nav>
  <span class="muted" id="linktxt"></span>
</header>
<div class="remotebar"><span>Remote view · monitor, pause, skip part and stop only</span>
  <span class="muted" id="remleft"></span><button id="extend">Extend 1 h</button></div>
<div class="statusbar">
  <div class="card status">
    <div class="job"><span class="state" id="state">—</span><span class="file" id="file"></span></div>
    <div class="muted" id="stage"></div>
    <div class="bar"><i id="barfill"></i></div>
    <div class="sub">
      <span id="pct">—</span><span id="eta"></span><span id="layer"></span><span id="perr" class="err"></span>
    </div>
  </div>
</div>
<main>
  <section class="panel" id="panel-monitor">
    <div class="remotecams">
      <div class="card">
        <div class="camhead"><span class="muted">Printer camera</span><span class="cambtns" id="rlightslot"></span></div>
        <div class="camwrap"><img id="rcam-bambu" class="zoomable" alt="printer camera"><div class="camoff" id="rcamoff-bambu">Printer camera needs LAN + Developer mode and the current access code.</div></div>
      </div>
      <div class="card">
        <div class="camhead"><span class="muted">Webcam</span></div>
        <div class="camwrap"><img id="rcam-webcam" class="zoomable" alt="webcam"><div class="camoff" id="rcamoff-webcam">Webcam unavailable or busy (another viewer).</div></div>
      </div>
    </div>
    <div class="monitor">
      <div class="card cam">
        <div class="camhead">
          <span class="muted" id="camlabel">Camera</span>
          <span class="cambtns"><span class="seg" id="camsrc"><button data-src="bambu">Printer</button><button data-src="webcam">Webcam</button></span>
            <span id="lightslot"><button id="light">Light</button></span><button id="camtoggle">Stop</button></span>
        </div>
        <div class="camwrap"><img id="cam" class="zoomable" alt="camera"><div class="camoff" id="camoff">Camera needs LAN + Developer mode and the current access code.</div></div>
      </div>
      <div class="right">
        <div class="card">
          <div class="grid">
            <div class="stat"><div class="k">Nozzle</div><div class="v" id="noz">—</div></div>
            <div class="stat"><div class="k">Bed</div><div class="v" id="bed">—</div></div>
            <div class="stat"><div class="k">Nozzle size</div><div class="v" id="nsz">—</div></div>
            <div class="stat"><div class="k">USB stick</div><div class="v" id="usb">—</div></div>
          </div>
        </div>
        <div class="card">
          <div class="btns">
            <button id="pause">Pause</button>
            <button id="resume">Resume</button>
            <button id="stop" class="stop">Stop print</button>
          </div>
          <div class="lanonly"><div class="muted" style="margin:14px 0 6px">Speed</div>
          <div class="seg" id="speed">
            <button data-lvl="1">Silent</button>
            <button data-lvl="2">Normal</button>
            <button data-lvl="3">Sport</button>
            <button data-lvl="4">Ludicrous</button>
          </div></div>
          <div class="muted" id="ctlmsg" style="margin-top:10px"></div>
        </div>
        <div class="card" id="partscard" style="display:none">
          <div class="muted" style="margin-bottom:10px">Parts on this plate · pick the ones to skip</div>
          <svg id="partmap" viewBox="0 0 256 256" aria-label="plate map"></svg>
          <div id="parts"></div>
          <div class="btns" style="margin-top:10px"><button id="skipbtn" class="stop" disabled>Skip selected</button></div>
          <div class="muted" id="skipmsg" style="margin-top:8px"></div>
        </div>
        <div class="card">
          <div class="muted" style="margin-bottom:10px">AMS filament</div>
          <div class="slots" id="slots"></div>
        </div>
      </div>
    </div>
  </section>

  <section class="panel hidden lanonly" id="panel-plates">
    <div class="card">
      <div class="muted" style="margin-bottom:10px">Plate wear: first layers on each 2 mm square, PETG counted twice. Back of the plate at the top, door at the bottom.</div>
      <div class="platemaps" id="platemaps"></div>
      <div class="muted" style="margin-top:10px">Dark: never used. Green, yellow, red: light, average, heavy use. After replacing a plate: <code>platemap.py reset N</code>.</div>
    </div>
  </section>

  <section class="panel hidden lanonly" id="panel-filament">
    <div class="card">
      <div id="filsum" style="margin-bottom:12px"></div>
      <div id="filslots" class="slots" style="margin-bottom:14px"></div>
      <table class="fil"><thead><tr><th>Spool</th><th>Left</th><th>Where</th><th></th></tr></thead><tbody id="filspools"></tbody></table>
      <form id="filadd" class="filadd">
        <input type="text" name="brand" placeholder="Brand (Insignia)">
        <select name="material"><option>PETG</option><option>PLA</option><option>ABS</option><option>ASA</option><option>TPU</option></select>
        <input type="text" name="color" placeholder="Color (clear)">
        <input type="text" name="grams" value="1000" title="grams of filament per spool">
        <input type="text" name="count" value="1" title="how many spools">
        <button type="submit">Add spools</button>
      </form>
      <div class="muted" id="filmsg" style="margin-top:8px">Grams left are estimates from each print's sliced grams. Weigh a spool (minus the empty spool) and use Set to correct it.</div>
    </div>
  </section>

  <section class="panel hidden lanonly" id="panel-settings">
    <div class="setup-grid">
      <div class="card">
        <h2>Printer connection</h2>
        <form data-setup="printer">
          <label>Printer LAN IP <input name="printer_ip" required placeholder="192.168.1.50"></label>
          <label>Printer serial <input name="printer_serial" autocomplete="off" placeholder="Optional with Bambu Studio config"></label>
          <label>LAN access code <input name="access_code" type="password" autocomplete="new-password" placeholder="Leave blank to use the saved code"></label>
          <details><summary>Where to find these</summary><p>Find the IP and LAN access code in the printer’s network settings. Find the serial in the printer’s device information. The serial and code can also come from a Bambu Studio config saved on this machine. The access code can change when you switch printer modes. Control requires LAN and Developer Mode.</p></details>
          <div><button type="submit">Save connection</button> <button type="button" data-test="printer">Test connection</button></div>
          <output aria-live="polite"></output>
        </form>
      </div>
      <div class="card">
        <h2>Phone alerts</h2>
        <form data-setup="phone">
          <label><input name="phone_alerts" type="checkbox"> Enable ntfy alerts</label>
          <ol>
            <li>Install ntfy on your phone and subscribe to a hard-to-guess topic on ntfy.sh.</li>
            <li>Enter the same topic below and save.</li>
            <li>Send a test and check your phone.</li>
          </ol>
          <label>ntfy topic <input name="topic" autocomplete="off"></label>
          <details><summary>Which alerts are sent?</summary><p>Print start and finish, printer errors, pauses or run-outs, and stalls. Anyone who knows an unprotected ntfy.sh topic can subscribe to it. Use a long random topic name.</p></details>
          <div><button type="submit">Save phone alerts</button> <button type="button" data-test="phone">Send test notification</button></div>
          <output aria-live="polite"></output>
        </form>
      </div>
    </div>
    <div class="setgrid">
      <div class="card">
        <div class="muted" style="margin-bottom:10px">Station settings · saved to config.toml</div>
        <div id="setfields"></div>
        <div class="muted" id="setmsg"></div>
      </div>
      <div class="card">
        <div class="muted" style="margin-bottom:10px">Remote access (&lt;server&gt;/printer/)</div>
        <div id="remstatus">—</div>
        <div class="setbtns">
          <button data-remote="on">On 4 h</button><button data-remote="allow">Allow latest relay login</button>
          <button data-remote="extend">Extend 1 h</button><button class="stop" data-remote="off">Off</button>
        </div>
        <div class="muted" id="remmsg"></div>
      </div>
    </div>
    <div class="setup-grid">
      <div class="card">
        <h2>Second camera</h2>
        <form data-setup="camera">
          <label>MJPEG stream URL <input name="webcam_url" type="url" placeholder="http://camera.local:8081/stream"></label>
          <details><summary>Which camera URL works?</summary><p>Use the HTTP or HTTPS MJPEG stream URL, including its path. For the Print Station webcam service, use its base URL. Save it, then preview the stream. Leave the URL blank to disable the second camera.</p></details>
          <div><button type="submit">Save camera</button> <button type="button" id="preview-camera">Preview saved camera</button></div>
          <output aria-live="polite"></output>
          <img id="setup-camera" alt="Second camera preview" hidden>
        </form>
      </div>
    </div>
  </section>
</main>
<div class="zoom" id="zoom"><div class="zbtns"><button id="zswitch">Other camera</button><button id="zclose">Close</button></div></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function temps(c,t){c=c==null?'—':Math.round(c); t=t==null?0:Math.round(t);
  return t>0? c+' → '+t+'°C' : c+'°C';}
let last={};
async function tick(){
  let d; try{ d=await (await fetch('api/status?refresh=1')).json(); }catch(e){ return; }
  last=d;
  const m=d.meta||{};
  $('link').className='dot '+(m.connected?'on':'off');
  $('linktxt').textContent=m.connected?('updated '+(m.age??'?')+'s ago'):('disconnected'+(m.error?': '+m.error:''));
  const st=d.state||'—';
  $('state').textContent=st; $('state').className='state '+st;
  $('file').textContent=d.file||'';
  $('stage').textContent=(m.connected && m.age!=null && m.age<=30)?(d.stage||''):'';
  const pct=d.percent==null?0:d.percent;
  $('barfill').style.width=pct+'%';
  $('pct').textContent=(d.percent==null?'—':pct+'%');
  $('eta').textContent=d.remaining?('~'+d.remaining+' min left'):'';
  $('layer').textContent=(d.layer!=null&&d.total_layer!=null)?('layer '+d.layer+'/'+d.total_layer):'';
  $('perr').textContent=(d.print_error&&d.print_error!==0)?('print_error '+d.print_error):'';
  $('noz').textContent=temps(d.nozzle,d.nozzle_target);
  $('bed').textContent=temps(d.bed,d.bed_target);
  $('nsz').textContent=d.nozzle_size?d.nozzle_size+' mm':'—';
  $('usb').textContent=!d.sdcard?'none':(d.usb_free_mb!=null?(d.usb_free_mb/1024).toFixed(1)+' GB free':'present')+(d.recording?' — video recording ON, fills the stick':'');
  const s=$('slots'); s.innerHTML='';
  (d.ams||[]).forEach(a=>{const row=document.createElement('div');row.className='slot';
    row.innerHTML=swatch(a)+
      '<b>slot '+a.slot+'</b> '+slotName(a)+
      ' <span class="muted">· '+(a.remain==null||a.remain<0?'?':a.remain+'%')+' left</span>';
    s.appendChild(row);});
  const running=(st==='RUNNING'), paused=(st==='PAUSE');
  $('pause').disabled=!running; $('resume').disabled=!paused;
  $('stop').disabled=!(running||paused||st==='PREPARE'||st==='SLICING');
  lightOn=(d.lights||[]).includes('on');
  const lb=$('light'); lb.classList.toggle('lit',lightOn);
  lb.textContent=lightOn?'Light: on':'Light: off';
  document.querySelectorAll('#speed button').forEach(b=>b.classList.toggle('on',+b.dataset.lvl===d.speed));
  showParts(d.parts);
}

// skip part: shown only while a multi-part job is running or paused (the server sends parts only then)
let partSig='', skipSel=new Set(), skipArm=null;
function showParts(parts){
  const card=$('partscard');
  if(!parts||parts.length<2){ card.style.display='none'; partSig=''; skipSel.clear(); return; }
  card.style.display='';
  const sig=parts.map(x=>x.id+(x.skipped?'s':'')).join(',');
  if(sig===partSig) return;            // unchanged: keep the user's ticks
  partSig=sig;
  parts.forEach(x=>{ if(x.skipped) skipSel.delete(x.id); });
  const map=$('partmap'), list=$('parts'); map.innerHTML=''; list.innerHTML='';
  const ns='http://www.w3.org/2000/svg';
  parts.forEach((x,n)=>{
    const num=n+1;
    if(x.bbox){ const [x0,y0,x1,y1]=x.bbox;
      const r=document.createElementNS(ns,'rect');
      r.setAttribute('x',x0); r.setAttribute('y',256-y1); r.setAttribute('width',Math.max(x1-x0,2)); r.setAttribute('height',Math.max(y1-y0,2));
      r.dataset.id=x.id; if(x.skipped) r.classList.add('gone');
      else r.addEventListener('click',()=>togglePart(x.id));
      map.appendChild(r);
      const t=document.createElementNS(ns,'text'); t.setAttribute('x',(x0+x1)/2); t.setAttribute('y',256-(y0+y1)/2); t.textContent=num;
      map.appendChild(t); }
    const row=document.createElement('label'); row.className='part'+(x.skipped?' gone':'');
    row.innerHTML='<input type="checkbox"'+(x.skipped?' disabled':'')+'> <b>'+num+'</b> '+esc(x.name)+(x.skipped?' · skipped':'');
    const cb=row.querySelector('input'); cb.checked=skipSel.has(x.id); cb.dataset.id=x.id;
    cb.addEventListener('change',()=>togglePart(x.id,cb.checked));
    list.appendChild(row);
  });
  map.style.display=parts.some(x=>x.bbox)?'':'none';
  syncSkip();
}
function togglePart(id,on){
  if(on===undefined) on=!skipSel.has(id);
  on?skipSel.add(id):skipSel.delete(id); syncSkip();
}
function syncSkip(){
  document.querySelectorAll('#parts input').forEach(cb=>cb.checked=skipSel.has(+cb.dataset.id));
  document.querySelectorAll('#partmap rect').forEach(r=>r.classList.toggle('sel',skipSel.has(+r.dataset.id)));
  const b=$('skipbtn'); clearTimeout(skipArm); skipArm=null;
  b.disabled=!skipSel.size; b.textContent=skipSel.size?('Skip '+skipSel.size+' part'+(skipSel.size>1?'s':'')):'Skip selected';
}
$('skipbtn').addEventListener('click',async()=>{
  const b=$('skipbtn'), n=skipSel.size; if(!n) return;
  if(!skipArm){ b.textContent='Confirm: skip '+n+' part'+(n>1?'s':'')+' (can\'t undo)';
    skipArm=setTimeout(syncSkip,6000); return; }
  clearTimeout(skipArm); skipArm=null; b.disabled=true; $('skipmsg').textContent='skipping…';
  try{ const r=await (await fetch('api/skip',{method:'POST',headers:{'Content-Type':'application/json'},
         body:JSON.stringify({ids:[...skipSel]})})).json();
    $('skipmsg').textContent=r.ok?'✓ skipped':'✗ '+(r.error||'failed');
    if(r.ok) skipSel.clear();
  }catch(e){ $('skipmsg').textContent='✗ skip failed: '+e; }
  partSig=''; syncSkip(); tick();
});
let lightOn=false;
async function send(cmd,btn){
  $('ctlmsg').textContent='…'; btn.disabled=true;
  try{ const r=await (await fetch('api/control/'+cmd,{method:'POST'})).json();
    $('ctlmsg').textContent=(r.ok?'✓ ':'✗ ')+cmd+' — '+JSON.stringify(r.reply);
  }catch(e){ $('ctlmsg').textContent='✗ '+cmd+' failed: '+e; }
  finally{ btn.disabled=false; }   // tick() re-applies the real enabled state on the next poll
  setTimeout(tick,600);
}
['pause','resume','stop'].forEach(c=>$(c).addEventListener('click',e=>send(c,e.target)));
$('light').addEventListener('click',e=>send(lightOn?'light_off':'light_on',e.target));

// speed: Silent/Normal/Sport/Ludicrous -> print_speed level
document.querySelectorAll('#speed button').forEach(b=>b.addEventListener('click',async()=>{
  const lvl=b.dataset.lvl; $('ctlmsg').textContent='setting speed…';
  document.querySelectorAll('#speed button').forEach(x=>x.disabled=true);
  try{ const r=await (await fetch('api/speed/'+lvl,{method:'POST'})).json();
    $('ctlmsg').textContent=(r.ok?'✓ speed ':'✗ speed ')+(r.speed||lvl);
  }catch(e){ $('ctlmsg').textContent='✗ speed failed: '+e; }
  finally{ document.querySelectorAll('#speed button').forEach(x=>x.disabled=false); setTimeout(tick,600); }
}));

// camera: an <img> on the MJPEG endpoint; toggle to spare CPU, show a hint if it won't load.
let camOn=true, camSrc='bambu';
try{camSrc=localStorage.getItem('camsrc')||'bambu';}catch(e){}
const camNames={bambu:'Printer camera',webcam:'Webcam'};
function camUrl(src){return 'cam.mjpeg?src='+src+'&t='+Date.now();}
function setSrc(src,note){camSrc=src; try{localStorage.setItem('camsrc',src);}catch(e){}
  document.querySelectorAll('#camsrc button').forEach(b=>b.classList.toggle('on',b.dataset.src===src));
  $('camlabel').textContent=note||camNames[src];}
// Streams end after 10 minutes (the station enforces it too) and pause while the tab is hidden.
const CAM_LIMIT=600000; let camTimer=null, camHidden=false, rcamOn=false, rcamTimer=null;
function camPaused(off,again,why,retryIn){off.style.display='flex';off.textContent=(why||'Camera paused after 10 minutes.')+' ';
  const b=document.createElement('button');
  b.addEventListener('click',e=>{e.stopPropagation();again();});off.appendChild(b);camCooldown(b,retryIn||0);}
// The station allows one camera connect a minute, whoever asks; the button waits it out.
function camCooldown(b,left){const tick=()=>{b.disabled=left>0;b.textContent=left>0?`Reconnect in ${left} s`:'Reconnect camera';if(left--<=0)clearInterval(t);};const t=setInterval(tick,1000);tick();}
function camPause(){camStop();$('camtoggle').textContent='Start';camPaused($('camoff'),camStart);}
function camStart(){camOn=true;camHidden=false;clearTimeout(camTimer);camTimer=setTimeout(camPause,CAM_LIMIT);
  $('camoff').style.display='none';$('cam').style.display='block';
  setSrc(camSrc,$('camlabel').dataset.note); $('camlabel').dataset.note='';
  $('cam').src=camUrl(camSrc);$('camtoggle').textContent='Stop';}
document.querySelectorAll('#camsrc button').forEach(b=>b.addEventListener('click',()=>{camSrc=b.dataset.src;camStart();}));
function camStop(){camOn=false;clearTimeout(camTimer);$('cam').src='';$('cam').style.display='none';
  $('camoff').style.display='flex';$('camoff').textContent='Camera stopped.';$('camtoggle').textContent='Start';}
$('cam').addEventListener('error',()=>{if(!camOn||!$('cam').getAttribute('src'))return;
  if(camSrc==='bambu'){$('camlabel').dataset.note='Webcam (printer camera unavailable)';camSrc='webcam';camStart();return;}
  $('cam').style.display='none';$('camoff').style.display='flex';
  $('camoff').textContent='Webcam unavailable or busy (another viewer).';});
$('cam').addEventListener('load',()=>{if(camOn){$('camoff').style.display='none';$('cam').style.display='block';}});
$('camtoggle').addEventListener('click',()=>camOn?camStop():camStart());
// A stopped camera gets a manual reconnect; one still starting gets a note (the printer camera can take a minute).
const NOT_RESPONDING='Camera not responding.', STARTING='Starting camera (can take a minute)…';
function camWait(off,h){if(h.state!=='live'&&h.frame_age_seconds===null){off.style.display='flex';off.textContent=STARTING;}}
setInterval(async()=>{if(document.hidden||!(camOn||rcamOn))return;
  try{const h=await (await fetch('api/camera-health')).json();
    if(document.body.classList.contains('remote')){
      if(rcamOn)['bambu','webcam'].forEach(src=>{if(!$('rcam-'+src).getAttribute('src'))return;
        if(h[src].state==='stopped'){$('rcam-'+src).src='';camPaused($('rcamoff-'+src),rcamStart,NOT_RESPONDING,h[src].retry_in);}else camWait($('rcamoff-'+src),h[src]);});
    }else if(camOn&&h[camSrc].state==='stopped'){camStop();$('camtoggle').textContent='Start';camPaused($('camoff'),camStart,NOT_RESPONDING,h[camSrc].retry_in);}
    else if(camOn)camWait($('camoff'),h[camSrc]);
  }catch(e){}},5000);
document.addEventListener('visibilitychange',()=>{
  if(document.body.classList.contains('remote'))return;
  if(document.hidden&&camOn){camStop();camHidden=true;}
  else if(!document.hidden&&camHidden)camStart();});

// tabs: Monitor / Settings, sharing the status bar above.
function showTab(name){
  document.querySelectorAll('.tab-btn').forEach(b=>b.classList.toggle('on',b.dataset.tab===name));
  document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('hidden',p.id!=='panel-'+name));
  if(name==='settings'){camStop();loadSettings();loadSetup();}
  else if(name==='plates'){camStop();loadPlates();}
  else if(name==='filament'){camStop();loadFilament();}
  else if(!document.body.classList.contains('remote')){stopPreview();camStart();}
}
document.querySelectorAll('.tab-btn').forEach(b=>b.addEventListener('click',()=>showTab(b.dataset.tab)));
// plates tab: one wear map per plate side
async function loadPlates(){
  const box=$('platemaps');
  try{
    const r=await fetch('/api/platemap');
    if(!r.ok) throw Error('Could not load the plate map.');
    const d=await r.json(), t=Date.now();
    box.innerHTML=d.sides.map(s=>`<figure><img src="/api/platemap/${s.side}.png?t=${t}" alt="side ${s.side} wear"><figcaption>Side ${s.side}${d.no_print[s.side]?' · do not print ('+d.no_print[s.side]+')':''}<br><span class="muted">${s.jobs} prints · ${s.used_pct}% of the plate used</span></figcaption></figure>`).join('');
  }catch(e){box.textContent=e.message;}
}
// filament tab: inventory of every spool
async function filPost(url,body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json().catch(()=>({}));
  $('filmsg').textContent=d.ok?(d.message||'Saved.'):(d.error||'Failed.');
  loadFilament();
}
async function loadFilament(){
  try{
    const r=await fetch('/api/filament'); if(!r.ok) throw Error('Not available here.');
    const d=await r.json();
    $('filsum').textContent=d.summary;
    const byId=Object.fromEntries(d.spools.map(s=>[s.id,s]));
    $('filslots').innerHTML=Object.entries(d.slots).filter(([k,v])=>v.loaded).sort((a,b)=>a[0]-b[0]).map(([k,v])=>{
      const s=byId[v.spool];
      if(s) return `<div>Slot ${+k+1}: ${esc(s.name)} <span class="muted">· ${Math.round(s.left_g)} g${v.tag?' · tagged':''}</span></div>`;
      const opts=d.spools.filter(x=>x.slot===null&&(!v.type||x.material===v.type)).map(x=>`<option value="${x.id}">${esc(x.name)} (${Math.round(x.left_g)} g)</option>`).join('');
      return `<div>Slot ${+k+1}: unknown ${esc(v.type||'')}${v.tag?' (new tag)':''} <select data-slot="${k}" style="width:auto">${opts||'<option value="">add the spool below first</option>'}</select> <button data-assign="${k}">This one</button></div>`;
    }).join('');
    $('filspools').innerHTML=d.spools.map(s=>`<tr><td>${esc(s.name)}</td><td>${Math.round(s.left_g)} g</td><td>${s.slot===null?'shelf':'slot '+(s.slot+1)}</td>
      <td><input type="text" data-left="${s.id}" placeholder="grams"> <button data-set="${s.id}">Set</button> <button data-gone="${s.id}">Used up</button></td></tr>`).join('')||'<tr><td colspan="4" class="muted">No spools yet.</td></tr>';
  }catch(e){$('filsum').textContent=e.message;}
}
$('panel-filament').addEventListener('click',e=>{
  const b=e.target.closest('button'); if(!b) return;
  if(b.dataset.assign!==undefined){const v=document.querySelector(`select[data-slot="${b.dataset.assign}"]`).value; if(v) filPost('/api/filament/assign',{slot:+b.dataset.assign,spool:+v});}
  else if(b.dataset.set){const v=document.querySelector(`input[data-left="${b.dataset.set}"]`).value; if(v) filPost('/api/filament/spools/'+b.dataset.set,{left_g:+v});}
  else if(b.dataset.gone){filPost('/api/filament/spools/'+b.dataset.gone,{gone:true});}
});
$('filadd').addEventListener('submit',e=>{
  e.preventDefault(); const f=new FormData(e.target);
  filPost('/api/filament/spools',{brand:f.get('brand'),material:f.get('material'),color:f.get('color'),grams:+f.get('grams'),count:+f.get('count')});
});
// settings tab
function setupProminence(configured){
  document.body.classList.toggle('needs-setup',!configured);
  document.querySelector('[data-tab="settings"]').textContent=configured?'Settings':'Set up printer';
}
async function loadSetup(){
  try{
    const r=await fetch('/api/setup');
    if(!r.ok) throw Error('Could not load setup settings.');
    const data=await r.json();
    setupProminence(data.configured);
    for(const form of document.querySelectorAll('[data-setup]')){
      for(const input of form.querySelectorAll('input')){
        if(input.type==='checkbox') input.checked=!!data[input.name];
        else if(input.type!=='password') input.value=data[input.name]??'';
      }
    }
  }catch(e){$('setmsg').textContent=e.message;}
}
async function setupAction(form,url,body){
  const output=form.querySelector('output');
  const buttons=form.querySelectorAll('button');
  buttons.forEach(button=>button.disabled=true);
  output.textContent='Working…';
  try{
    const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await r.json();
    if(!data.ok) throw Error(data.error||'Request failed.');
    if('configured' in data) setupProminence(data.configured);
    output.textContent=data.message||'Saved.';
    return true;
  }catch(e){output.textContent=e.message;return false;}
  finally{buttons.forEach(button=>button.disabled=false);}
}
document.querySelectorAll('[data-setup]').forEach(form=>form.addEventListener('submit',async event=>{
  event.preventDefault();
  const data={};
  for(const input of form.querySelectorAll('input')){
    data[input.name]=input.type==='checkbox'?input.checked:input.value;
  }
  if(await setupAction(form,'/api/setup/'+form.dataset.setup,data)){
    form.querySelectorAll('input[type="password"]').forEach(input=>input.value='');
  }
}));
document.querySelectorAll('[data-test]').forEach(button=>button.addEventListener('click',()=>{
  setupAction(button.form,'/api/setup-test/'+button.dataset.test,{});
}));
let previewTimer;
function stopPreview(){
  clearTimeout(previewTimer);
  $('setup-camera').removeAttribute('src');
  $('setup-camera').hidden=true;
}
$('setup-camera').addEventListener('error',()=>{
  if(!$('setup-camera').hasAttribute('src')) return;
  stopPreview();
  $('preview-camera').form.querySelector('output').textContent='Camera unavailable. Check the saved MJPEG URL.';
});
$('preview-camera').addEventListener('click',()=>{
  stopPreview();
  $('setup-camera').hidden=false;
  $('setup-camera').src=camUrl('webcam');
  previewTimer=setTimeout(stopPreview,60000);
});
async function loadSettings(){
  const r=await fetch('/api/settings'); if(!r.ok){$('setmsg').textContent='Not available here.';return;}
  showSettings(await r.json());
}
function showSettings(d){
  const box=$('setfields'); box.innerHTML='';
  for(const f of d.fields){
    const row=document.createElement('div'); row.className='setrow';
    const lab=document.createElement('label'); lab.textContent=f.label;
    const h=document.createElement('span'); h.className='muted'; h.textContent=f.help; lab.appendChild(h);
    const inp=document.createElement('input');
    if(f.type==='bool'){inp.type='checkbox'; inp.checked=!!f.value;}
    else{inp.type='number'; inp.min=f.min; inp.max=f.max; inp.value=f.value;}
    inp.addEventListener('change',()=>saveSetting(f.key, f.type==='bool'?inp.checked:inp.value));
    row.append(lab,inp); box.appendChild(row);
  }
  $('remstatus').textContent='Remote: '+d.remote.status;
}
async function saveSetting(key,value){
  $('setmsg').textContent='Saving…';
  const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({[key]:value})});
  const d=await r.json();
  if(d.ok){showSettings(d); $('setmsg').textContent='Saved.';} else {$('setmsg').textContent=d.error; loadSettings();}
}
document.querySelectorAll('[data-remote]').forEach(b=>b.addEventListener('click',async()=>{
  $('remmsg').textContent='Working…';
  const r=await fetch('/api/settings/remote',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:b.dataset.remote})});
  const d=await r.json();
  if(d.remote)$('remstatus').textContent='Remote: '+d.remote.status;
  $('remmsg').textContent=d.ok?'Done.':d.error;
}));

function swatch(a){return a.clear?'<span class="sw clear" title="clear"></span>':'<span class="sw" style="background:'+(a.color||'#444')+'"></span>';}
function slotName(a){return (a.name||'empty')+(a.clear&&!/translucent|clear|transparent/i.test(a.name||'')?' (clear)':'');}
// remote: time left until access closes, and a one-hour extension
let remExp=0;
async function remoteInfo(){try{remExp=(await (await fetch('api/remote')).json()).expires||0;}catch(e){}}
function remTick(){if(!remExp)return; const s=Math.max(0,Math.round(remExp-Date.now()/1000));
  $('remleft').textContent=s?('closes in '+Math.floor(s/3600)+'h '+String(Math.floor(s%3600/60)).padStart(2,'0')+'m'):'access closed';}
$('extend').addEventListener('click',async e=>{e.target.disabled=true;
  try{const r=await (await fetch('api/remote/extend',{method:'POST'})).json(); if(r.ok)remExp=r.expires;}catch(err){}
  e.target.disabled=false; remTick();});
if(document.body.classList.contains('remote')){remoteInfo().then(remTick); setInterval(remTick,15000); setInterval(remoteInfo,60000);}

// remote: both cameras side by side, one full-size frame a second each
function rcamStart(){rcamOn=true;clearTimeout(rcamTimer);rcamTimer=setTimeout(()=>rcamStop(true),CAM_LIMIT);
  ['bambu','webcam'].forEach(src=>{$('rcamoff-'+src).style.display='none';$('rcam-'+src).src=camUrl(src);});}
function rcamStop(paused){rcamOn=false;clearTimeout(rcamTimer);
  ['bambu','webcam'].forEach(src=>{$('rcam-'+src).src='';
    if(paused)camPaused($('rcamoff-'+src),rcamStart);});}
function remoteCams(){
  $('rlightslot').appendChild($('light'));
  ['bambu','webcam'].forEach(src=>{const img=$('rcam-'+src), off=$('rcamoff-'+src);
    img.addEventListener('load',()=>{off.style.display='none';});
    img.addEventListener('error',()=>{if(!rcamOn||!img.getAttribute('src'))return; img.src='';
      camPaused(off,rcamStart,NOT_RESPONDING);});});   // manual reconnect only
  document.addEventListener('visibilitychange',()=>{if(document.hidden){if(rcamOn){rcamStop(false);rcamTimer='hidden';}}
    else if(rcamTimer==='hidden')rcamStart();});
  rcamStart();
}

// click a camera to fill the window; Esc or click again to return
let zoomed=null, zoomHome=null;
function zoomOpen(img){zoomClose(); zoomHome=img.parentNode; zoomed=img;
  $('zoom').insertBefore(img,$('zoom').firstChild); $('zoom').classList.add('on');}
function zoomClose(){if(!zoomed)return; zoomHome.insertBefore(zoomed,zoomHome.firstChild);
  zoomed=null; $('zoom').classList.remove('on');}
document.querySelectorAll('.zoomable').forEach(i=>i.addEventListener('click',()=>zoomed===i?zoomClose():zoomOpen(i)));
$('zclose').addEventListener('click',zoomClose);
document.addEventListener('keydown',e=>{if(e.key==='Escape')zoomClose();});
$('zswitch').addEventListener('click',()=>{
  if(document.body.classList.contains('remote')){
    zoomOpen($(zoomed&&zoomed.id==='rcam-bambu'?'rcam-webcam':'rcam-bambu'));
  }else{camSrc=camSrc==='bambu'?'webcam':'bambu'; camStart();}});

if(document.body.classList.contains('remote')) remoteCams(); else camStart();
tick(); setInterval(tick,2000);
</script>
</body></html>"""


if __name__ == "__main__":
    threading.Thread(target=_mqtt_loop, daemon=True).start()
    from werkzeug.serving import make_server
    remote = make_server("127.0.0.1", REMOTE_PORT, app, threaded=True)
    threading.Thread(target=remote.serve_forever, daemon=True).start()
    if siteconf.get("mobile_enabled"):
        from mobile.app import create_app
        mobile_app = create_app(_mobile_status, _cameras, devices=_mobile_devices, push=_mobile_push,
                                origin=siteconf.get("mobile_origin"), on_view=lambda: _link.demand(time.time()))
        mobile_server = make_server("127.0.0.1", 8080, mobile_app, threaded=True)
        threading.Thread(target=mobile_server.serve_forever, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
