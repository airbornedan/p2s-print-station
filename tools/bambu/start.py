"""Start a print of a .gcode.3mf already on the P2S USB stick. LAN + Developer mode only.
    P2S_ACCESS_CODE=<code> python3 start.py <name.gcode.3mf> <ams_slot 0-3 | slot,slot,...> [url] [--local <path to the same .gcode.3mf>] [--vibration] [--side N] [--any-side] [--any-nozzle]
Plate side: --side N names it; otherwise it homes, lowers the bed to the reading height and counts the dots
(plateside.py). Refuses a do-not-print side (2, 5) unless --any-side, and a side it can't read.
Maps the model filament to the given AMS slot; for a multi-color print, a comma list gives filament 1's slot,
filament 2's slot, ... (e.g. 2,0,3). Bed-level on; flow calibration off; vibration calibration only with --vibration.
ams_mapping needs one entry per project filament (-1 = unused); with --local it is read from the
file's slice_info, so a project with several filaments (model on filament 2 of 5) maps correctly.
A started job with --local adds its first layer to the plate wear map (platemap.py).
Nozzle: with --local, refuses when the file was sliced for a different nozzle size than the printer reports
(or the printer's can't be read) unless --any-nozzle; without --local it is not checked.
A file on the USB/SD card is addressed as ftp:///<name> (per OpenBambuAPI), NOT file:///sdcard/<name>."""
import json, os, re, sys, time, zipfile


def parse_slots(arg):
    """'2' -> [2]; '2,0,3' -> [2, 0, 3] (filament 1, 2, 3's AMS slots)."""
    slots = [int(x) for x in arg.split(",")]
    if any(not 0 <= s <= 3 for s in slots):
        raise ValueError("AMS slots are 0-3: %s" % arg)
    return slots


def mapping(path, slots):
    """One entry per project filament: its AMS slot, or -1 if unused. One slot serves every used filament."""
    if not path:
        return list(slots)
    info = zipfile.ZipFile(path).read("Metadata/slice_info.config").decode()
    m = re.search(r'key="filament_maps" value="([^"]*)"', info)
    used = [int(x) for x in re.findall(r'<filament id="(\d+)"', info)]
    n = max([len(m.group(1).split()) if m else 0] + used)
    if len(slots) > 1 and max(used, default=0) > len(slots):
        raise ValueError("the file uses filament %d; give a slot for each filament" % max(used))
    return [(slots[i] if len(slots) > 1 else slots[0]) if i + 1 in used else -1 for i in range(n)]


def sliced_nozzle(path):
    """Nozzle diameter (mm) the file was sliced for, or None."""
    info = zipfile.ZipFile(path).read("Metadata/slice_info.config").decode()
    m = re.search(r'key="nozzle_diameters" value="([\d.]+)', info) or re.search(r'nozzle_diameter="([\d.]+)"', info)
    return float(m.group(1)) if m else None


def nozzle_problem(sliced, reported):
    """Why the print must not start, or None when the sizes match."""
    if sliced is None:
        return "nozzle: the file doesn't say which nozzle it was sliced for; pass --any-nozzle"
    if reported is None:
        return "nozzle: couldn't read the printer's nozzle size; pass --any-nozzle"
    if abs(sliced - reported) > 0.001:
        return ("nozzle: sliced for %g mm, printer is set to %g mm; set the nozzle on the printer screen "
                "or reslice with --nozzle %g" % (sliced, reported, reported))
    return None


def filament_warnings(local, ams_mapping, timeout=5):
    """Warnings for loaded spools the station's inventory says are too low for this print (never refuses)."""
    import urllib.request
    import siteconf
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "print_station"))
    from filament import sliced_grams
    need = {}
    for fid, g in sliced_grams(local).items():
        if fid - 1 < len(ams_mapping) and ams_mapping[fid - 1] >= 0:
            need[ams_mapping[fid - 1]] = need.get(ams_mapping[fid - 1], 0) + g
    url = "http://127.0.0.1:%d/api/filament" % int(siteconf.get("port"))
    d = json.load(urllib.request.urlopen(url, timeout=timeout))
    spools = {s["slot"]: s for s in d["spools"] if s["slot"] is not None}
    return ["filament: slot %d (%s) has about %d g; this print needs %d g" % (slot + 1, spools[slot]["name"],
            spools[slot]["left_g"], g) for slot, g in sorted(need.items()) if slot in spools and spools[slot]["left_g"] < g]


def printer_nozzle(timeout=8):
    """The printer's nozzle size setting (mm) from one status report, or None."""
    import p2s
    got = {}

    def on_message(c, u, m):
        p = json.loads(m.payload).get("print", {})
        if "nozzle_diameter" in p:
            got["d"] = p["nozzle_diameter"]
    c, sn = p2s.connect(on_message)
    c.loop_start()
    p2s.request(c, sn, {"pushing": {"sequence_id": "0", "command": "pushall"}})
    for _ in range(int(timeout * 2)):
        if "d" in got:
            break
        time.sleep(0.5)
    c.loop_stop(); c.disconnect()
    try:
        return float(got["d"])
    except (KeyError, TypeError, ValueError):
        return None


def main():
    import p2s
    args = sys.argv[1:]
    local = None
    vibration = "--vibration" in args
    any_side = "--any-side" in args
    any_nozzle = "--any-nozzle" in args
    args = [a for a in args if a not in ("--vibration", "--any-side", "--any-nozzle")]
    given = None
    if "--side" in args:
        i = args.index("--side"); given = int(args[i + 1]); del args[i:i + 2]
        if not 1 <= given <= 6:
            sys.exit("plate sides are 1-6")
    if "--local" in args:
        i = args.index("--local"); local = args[i + 1]; del args[i:i + 2]
    name = args[0]
    url = args[2] if len(args) > 2 else "ftp:///%s" % name
    try:
        ams_mapping = mapping(local, parse_slots(args[1]))
    except ValueError as exc:
        sys.exit(str(exc))
    if local:
        import gcodecheck
        if gcodecheck.start_problems(local):
            sys.exit(" ".join(gcodecheck.start_problems(local)))
        if not any_nozzle:
            problem = nozzle_problem(sliced_nozzle(local), printer_nozzle())
            if problem:
                sys.exit(problem)
        try:
            for w in filament_warnings(local, ams_mapping):
                print("WARNING", w)
        except Exception as exc:
            print("filament: not checked (%s)" % exc)
    import plateside
    if given:
        side = given
    else:
        try:
            plateside.to_read_height()
            side = plateside.side()
        except Exception as exc:
            sys.exit("plate side: camera check failed (%s); pass --side N" % exc)
        if not side:
            sys.exit("plate side: no dots read; check the plate and pass --side N")
    refused = plateside.no_print()
    if side in refused and not any_side:
        sys.exit("plate side %d: do not print (%s); swap the plate or pass --any-side" % (side, refused[side]))
    print("plate side %d%s" % (side, " (given)" if given else ""))
    ams_mapping2 = [{"ams_id": 0, "slot_id": s} if s >= 0 else {"ams_id": 255, "slot_id": 255} for s in ams_mapping]
    seq = p2s.sequence_id()
    payload = {"print": {"sequence_id": seq, "command": "project_file",
        "param": "Metadata/plate_1.gcode", "subtask_name": name.replace(".gcode.3mf", ""),
        "url": url, "md5": "", "file": "",
        "bed_type": "auto", "timelapse": False, "bed_leveling": True,
        "flow_cali": False, "vibration_cali": vibration, "layer_inspect": False,
        "use_ams": True, "ams_mapping": ams_mapping, "ams_mapping2": ams_mapping2,
        "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0"}}
    job = name.replace(".gcode.3mf", "")
    acks, states = [], []

    def on_message(c, u, m):
        p = json.loads(m.payload).get("print", {})
        if p.get("command") == "project_file" and p.get("sequence_id") == seq:
            acks.append((p.get("result"), p.get("reason")))
        if "gcode_state" in p:
            states.append((p["gcode_state"], p.get("subtask_name"), p.get("print_error")))
    c, sn = p2s.connect(on_message)
    c.loop_start(); time.sleep(1)
    states.clear()          # only reports that arrive after the request count
    p2s.request(c, sn, payload)
    started = False
    for i in range(40):     # up to 20 s for the printer to pick the job up
        time.sleep(0.5)
        if acks and (acks[-1][0] or "").upper() not in ("", "SUCCESS"):
            break           # refused outright
        if any(st in ("PREPARE", "SLICING", "RUNNING") and sub == job for st, sub, _ in states):
            started = True
            break
        if i % 6 == 5:
            p2s.request(c, sn, {"pushing": {"sequence_id": "2", "command": "pushall"}})
    c.loop_stop(); c.disconnect()
    print("ack:", acks[-1] if acks else "none")
    print("state:", states[-1] if states else "none")
    if started:
        record_wear(local, side, job)
    # Exit 0 only when the printer reports this job preparing or running (an old RUNNING/SUCCESS doesn't count).
    sys.exit(0 if started else 1)


def record_wear(local, side, job):
    """Add the job's first layer to the plate wear map (platemap.py); never stops a started print."""
    if not local:
        print("plate map: not recorded (no --local file)")
        return
    try:
        import platemap
        cells, w = platemap.record(local, side, job)
        print("plate map: side %d, %d cells x%d" % (side, cells, w))
    except Exception as exc:
        print("plate map: not recorded (%s)" % exc)


if __name__ == "__main__":
    main()
