"""Room temperature by the printer, for slice.py's cold-room mode.

The P2S reports no chamber temperature. An idle bed with its heater off (target 0) and below
IDLE_MAX_C has cooled to about room temperature, so that reading stands in; a warm bed gives None.
A room sensor on Dumont would replace this later.
"""
import json
import threading

IDLE_MAX_C = 30


def from_report(p):
    """Room temperature (C) from a printer report, or None if the bed is heating or still warm."""
    try:
        target, bed = float(p["bed_target_temper"]), float(p["bed_temper"])
    except (KeyError, TypeError, ValueError):
        return None
    return bed if target == 0 and bed < IDLE_MAX_C else None


def room_temp(timeout=8):
    """Ask the printer for a full report; room temperature (C) or None."""
    import p2s
    got, done = {}, threading.Event()

    def on_message(client, userdata, msg):
        try:
            p = json.loads(msg.payload).get("print", {})
        except ValueError:
            return
        if "bed_temper" in p and "bed_target_temper" in p:
            got.update(p)
            done.set()

    try:
        c, sn = p2s.connect(on_message)
    except Exception:
        return None
    try:
        c.loop_start()
        for _ in range(max(1, int(timeout // 2))):   # resend: the first may go before the subscription
            p2s.request(c, sn, {"pushing": {"sequence_id": "0", "command": "pushall"}})
            if done.wait(2):
                break
    finally:
        try:
            c.loop_stop()
            c.disconnect()
        except Exception:
            pass
    return from_report(got) if got else None
