"""Print station — LAN web UI for the Bambu P2S.

Monitor (status, cameras, pause/resume/stop/light, skip part) and Settings. Prints are sliced and sent from tools/bambu.
Control commands need the printer in LAN + Developer mode; pass the code:
    P2S_ACCESS_CODE=<lan code> python3 station.py
then open http://<this-box>:8078/ on the LAN.
Site settings (printer IP, paths) come from config.toml; see tools/bambu/siteconf.py.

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
import page as web_page

from flask import Flask, abort, jsonify, request, Response, send_from_directory  # noqa: E402

PORT = siteconf.get("port")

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
                      blob_g=float(siteconf.get("purge_blob_g")),
                      capacity_blobs=int(siteconf.get("purge_bin_capacity_blobs")),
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


# One reader serves every viewer at the local page's rate; mobile viewers take 1 fps from it.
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

@app.before_request
def _same_origin_only():
    """Refuse posts from other sites' pages (a browser on the LAN can be made to post here).
    Browsers send Origin on cross-site posts; scripts and curl send none."""
    origin = request.headers.get("Origin")
    if request.method != "POST" or not origin:
        return None
    if urlparse(origin).netloc != request.host:
        return jsonify({"ok": False, "error": "cross-site request refused"}), 403
    return None


@app.get("/cam.mjpeg")
def cam_mjpeg():
    """?src=bambu (printer camera, default) or webcam."""
    import uuid
    source = request.args.get("src", "bambu")
    if source not in ("bambu", "webcam"):
        return jsonify(error="Unknown camera"), 400
    owner = "desktop-" + uuid.uuid4().hex
    try:
        key = _cameras.acquire(owner, source)
    except ValueError:
        return jsonify(error="Too many viewers"), 429
    gen = _cameras.frames(key, owner, fps=10 if source == "bambu" else 5, auto_renew=True)
    return Response(gen, mimetype="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/camera-frame")
def api_camera_frame():
    """One fresh printer-camera JPEG from the shared reader, for tools/bambu/cam.py (LAN only).
    The printer camera takes one connection; a tool opening its own drops every viewer."""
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
    return jsonify(_status())


def _status():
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
    return out


# What the away-from-home page may see: named fields only, nothing passed through by default.
_AWAY_FIELDS = ("stage", "state", "file", "percent", "remaining", "layer", "total_layer", "nozzle", "nozzle_target",
                "bed", "bed_target", "nozzle_size", "sdcard", "usb_free_mb", "recording", "print_error")


def _away_status():
    d = _status()
    out = {k: d[k] for k in _AWAY_FIELDS}
    out["meta"] = {k: d["meta"][k] for k in ("connected", "age")}
    out["ams"] = [{k: a[k] for k in ("slot", "type", "name", "color", "clear", "remain")} for a in d["ams"]]
    return out


def _away_filament():
    d = _filament.status()
    return dict(summary=_filament.summary(),
                spools=[{k: s[k] for k in ("id", "name", "material", "left_g", "slot")} for s in d["spools"]],
                slots={k: dict(loaded=bool(v.get("loaded")), spool=v.get("spool"), type=v.get("type"), tag=bool(v.get("tag")))
                       for k, v in d["slots"].items()})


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


# ---- Settings tab (LAN only) ----
def _settings_view():
    fields = [{"key": k, "label": label, "type": "bool" if typ is bool else "int", "min": lo, "max": hi,
               "help": hlp, "value": siteconf.get(k)} for k, label, typ, lo, hi, hlp in site_settings.FIELDS if k != "phone_alerts"]
    return {"fields": fields}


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


# ---- filament inventory (LAN only) ----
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
    via_notices = (request.headers.get("X-Via") == "notices" and request.remote_addr in ("127.0.0.1", "::1"))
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
    via_notices = (request.headers.get("X-Via") == "notices" and request.remote_addr in ("127.0.0.1", "::1"))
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


# ---- plate wear map (tools/bambu/platemap.py; LAN only) ----

@app.get("/api/platemap")
def platemap_summary():
    return jsonify(_plates())


def _plates():
    import platemap, plateside
    db = platemap.connect()
    try:
        return dict(sides=platemap.summary(db), no_print={str(k): v for k, v in plateside.no_print().items()})
    finally:
        db.close()


@app.get("/api/platemap/<int:side>.png")
def platemap_png(side):
    if not 1 <= side <= 6:
        return jsonify(ok=False, error="plate sides are 1-6"), 404
    return Response(_plate_png(side), mimetype="image/png", headers={"Cache-Control": "no-store"})


def _plate_png(side):
    import platemap
    db = platemap.connect()
    try:
        return platemap.png(db, side)
    finally:
        db.close()


@app.get("/")
def index():
    return Response(web_page.render("home", _printer_configured()), mimetype="text/html")


@app.get("/ui/<name>")
def ui(name):
    return send_from_directory(web_page.asset("home", name) or abort(404), name)



if __name__ == "__main__":
    threading.Thread(target=_mqtt_loop, daemon=True).start()
    from werkzeug.serving import make_server
    if siteconf.get("mobile_enabled"):
        from mobile.app import create_app
        mobile_app = create_app(_cameras, devices=_mobile_devices, push=_mobile_push,
                                origin=siteconf.get("mobile_origin"), on_view=lambda: _link.demand(time.time()),
                                read=dict(view=_away_status, filament=_away_filament, plates=_plates, plate_png=_plate_png))
        mobile_server = make_server("127.0.0.1", 8080, mobile_app, threaded=True)
        threading.Thread(target=mobile_server.serve_forever, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
