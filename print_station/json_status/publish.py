"""The station's latest status, as a restricted snapshot upload."""
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

from schema import clean

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote"))
import printer_remote

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "bambu"))
import siteconf


def observe():
    """Read the station's latest report (it holds the only printer connection); never connect here."""
    values, observed, ams_observed = {}, None, None
    try:
        url = "http://127.0.0.1:%d/api/snapshot" % siteconf.get("port")
        with urllib.request.urlopen(url, timeout=10) as response:
            snap = json.load(response)
        if snap.get("connected"):
            values = dict(snap.get("values") or {})
            values["ams"] = snap.get("ams") or []
            observed, ams_observed = snap.get("observed"), snap.get("ams_observed")
    except Exception:
        # No raw network exceptions or identifiers cross the public boundary.
        pass
    slots = []
    for unit in values.get("ams", []):
        for tray in unit.get("tray", []):
            slots.append({"unit": unit.get("id"), "slot_index": tray.get("id"),
                          "material": tray.get("tray_type"), "name": tray.get("tray_sub_brands"),
                          "color": "#" + (tray.get("tray_color") or "")[:6],
                          "remaining_percent": tray.get("remain")})
    return clean({"generated_at_unix": time.time(), "observed_at_unix": observed,
                  "ams_observed_at_unix": ams_observed, "state": values.get("gcode_state"),
                  "progress_percent": values.get("mc_percent"), "remaining_minutes": values.get("mc_remaining_time"),
                  "layer": values.get("layer_num"), "total_layers": values.get("total_layer_num"), "ams": slots})


if __name__ == "__main__":
    if not printer_remote.is_on():
        raise SystemExit("Remote access is off; not observing or publishing")
    document = observe()
    if not printer_remote.is_on():
        raise SystemExit("Remote access expired; not publishing")
    result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "-o", "IdentitiesOnly=yes", "-i", siteconf.path("status_key"),
                             siteconf.get("status_target")],
                            input=json.dumps(document), text=True, capture_output=True, timeout=25)
    if result.returncode:
        raise SystemExit("Status upload failed")
    print("Status snapshot published")
