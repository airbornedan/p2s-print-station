"""Which plate side is on the bed: counts the red-centered dots on its front edge in a chamber-camera frame.

    python plateside.py [frame.jpg]     # no file: grabs a frame from the camera where the bed is
    python plateside.py --read           # homes, lowers the bed to the reading height, then reads

Mark each plate side with 1-6 dots (silver with a red center) along its left edge (looking in), the camera side. Sides listed in config
no_print_sides are refused by start.py.
The camera reads them best from above: READ_DROP mm below where homing leaves the bed (checked on side 4).
"""
import json, os, sys, time

import numpy as np
from PIL import Image



def no_print():
    """{side: reason} for the plate sides config no_print_sides refuses."""
    import siteconf
    return {int(k): str(v) for k, v in (siteconf.get("no_print_sides") or {}).items()}

READ_DROP = 30      # mm the bed goes down from its homed position for the reading
MOVE_WAIT = 75      # s for homing and the drop; the printer reports no position


def red_blobs(img):
    """Centers (x, y) of small red blobs in the left 60% of the frame, at 1/2 scale."""
    a = np.asarray(img.convert("RGB").reduce(2), dtype=int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mask = (r > 100) & (r - g > 25) & (r - b > 8)   # far dots read pink (r-g ~40); the plate stays under 10
    mask[:, int(mask.shape[1] * 0.6):] = False
    seen, blobs = np.zeros_like(mask), []
    for y, x in zip(*np.nonzero(mask)):
        if seen[y, x]:
            continue
        stack, pts = [(y, x)], []
        seen[y, x] = True
        while stack:
            cy, cx = stack.pop()
            pts.append((cx, cy))
            for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                if 0 <= ny < mask.shape[0] and 0 <= nx < mask.shape[1] and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        if 3 <= len(pts) <= 300:   # a dot center is ~10-100 px at this scale; bigger red is a print or a spool
            blobs.append(tuple(np.mean(pts, axis=0)))
    return blobs


def count(img):
    """Number of dots in the longest evenly spaced row of red blobs; 0 if none."""
    blobs = sorted(red_blobs(img))
    best = 0
    for i, p in enumerate(blobs):        # grow a row from each blob: next one 10-60 px to the right
        row, cur = [p], p
        while True:
            nxt = [q for q in blobs if q[0] > cur[0] and 10 <= np.hypot(q[0] - cur[0], q[1] - cur[1]) <= 60]
            if not nxt:
                break
            cur = min(nxt, key=lambda q: np.hypot(q[0] - cur[0], q[1] - cur[1]))
            row.append(cur)
        best = max(best, len(row))
    return best if best <= 6 else 0


def grab():
    import tempfile, cam
    path = os.path.join(tempfile.mkdtemp(), "plate.jpg")
    with open(os.devnull, "w") as quiet:
        out, sys.stdout = sys.stdout, quiet
        try:
            cam.snap(path)
        finally:
            sys.stdout = out
    return Image.open(path)


def to_read_height():
    """Home, then lower the bed READ_DROP mm. Idle printer only; ValueError otherwise."""
    import p2s
    state, seq = {}, p2s.sequence_id()

    def on_message(c, u, m):
        p = json.loads(m.payload).get("print", {})
        state.update({k: p[k] for k in ("gcode_state",) if k in p})
    c, sn = p2s.connect(on_message)
    c.loop_start()
    p2s.request(c, sn, {"pushing": {"sequence_id": "0", "command": "pushall"}})
    for _ in range(20):
        if state:
            break
        time.sleep(0.5)
    st = state.get("gcode_state")
    if st not in ("IDLE", "FINISH", "FAILED"):
        c.loop_stop(); c.disconnect()
        raise ValueError("printer is %s, not idle" % st)
    p2s.request(c, sn, {"print": {"sequence_id": seq, "command": "gcode_line",
                                  "param": "G28\nG91\nG1 Z%d F600\nG90\nM400\n" % READ_DROP}})
    time.sleep(1)
    c.loop_stop(); c.disconnect()
    time.sleep(MOVE_WAIT)


def side(path=None):
    """Dot count (1-6) or 0 when none read."""
    return count(Image.open(path) if path else grab())


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg == "--read":
        to_read_height()
        arg = None
    n = side(arg)
    refused = no_print()
    print("plate side %d%s" % (n, " (do not print: %s)" % refused[n] if n in refused else "") if n
          else "plate side: no dots read")
