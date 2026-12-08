"""Place a part on the P2S plate away from its worn center (parts printed there come loose).

Plate mm, origin front-left; with --arrange 0 the slicer keeps mesh XY as plate XY."""
import json, os, re, struct, sys, zipfile

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "print_station"))
from plate_centre import centre_problem  # noqa: E402

PLATE = 256
EDGE = 8        # mm kept clear of the plate edge (room for a brim)
SPOTS = [(64, 64), (192, 64), (192, 192), (64, 192)]   # quadrant centers, used in turn


def load_tris(path):
    data = open(path, "rb").read()
    if data[:5].lower() == b"solid" and b"facet" in data[:2000].lower():
        v = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
        return np.array(v, dtype=float).reshape(-1, 3, 3)
    n = struct.unpack("<I", data[80:84])[0]
    body = np.frombuffer(data[84:84 + n * 50], dtype=np.uint8).reshape(n, 50)
    return body[:, 12:48].copy().view("<f4").reshape(n, 3, 3).astype(float)


def write_stl(path, tris):
    rec = np.zeros(len(tris), dtype=[("nrm", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    rec["v"] = tris
    with open(path, "wb") as f:
        f.write(b"\0" * 80 + struct.pack("<I", len(tris)) + rec.tobytes())


def bbox(tris):
    xy = tris[:, :, :2].reshape(-1, 2)
    return [float(xy[:, 0].min()), float(xy[:, 1].min()), float(xy[:, 0].max()), float(xy[:, 1].max())]


def move(tris, cx, cy):
    """Copy of tris with the footprint's bbox center at plate (cx, cy) and its base on z 0."""
    x0, y0, x1, y1 = bbox(tris)
    out = tris.copy()
    out[:, :, 0] += cx - (x0 + x1) / 2
    out[:, :, 1] += cy - (y0 + y1) / 2
    out[:, :, 2] -= tris[:, :, 2].min()
    return out


def on_plate(b):
    return b[0] >= 0 and b[1] >= 0 and b[2] <= PLATE and b[3] <= PLATE


def pick_spot(tris, radius, start=0):
    """First quadrant spot, from `start` round, where the part sits clear of the center circle and
    EDGE mm inside the plate (the spot slides toward the plate middle as far as the part needs).
    None if the part is too big to keep off the center."""
    x0, y0, x1, y1 = bbox(tris)
    hw, hh = (x1 - x0) / 2, (y1 - y0) / 2
    for i in range(len(SPOTS)):
        sx, sy = SPOTS[(start + i) % len(SPOTS)]
        cx = min(max(sx, EDGE + hw), PLATE - EDGE - hw)
        cy = min(max(sy, EDGE + hh), PLATE - EDGE - hh)
        b = [cx - hw - 5, cy - hh - 5, cx + hw + 5, cy + hh + 5]   # 5 mm for a brim
        if hw * 2 + 2 * EDGE <= PLATE and hh * 2 + 2 * EDGE <= PLATE and not _touches(b, radius):
            return (cx, cy), (start + i + 1) % len(SPOTS)
    return None, start


TOWER = (45, 60)   # room kept for a multi-color prime tower: 35 mm wide plus brim; depth grows with purging


def tower_spot(b, radius, gap=10):
    """Prime tower position (wipe_tower_x, wipe_tower_y: its front-left corner) in a plate corner, clear of
    the print's footprint b by gap mm and of the center circle; None if no corner is free."""
    w, d = TOWER
    for x, y in ((PLATE - EDGE - w, PLATE - EDGE - d), (EDGE, PLATE - EDGE - d),
                 (PLATE - EDGE - w, EDGE), (EDGE, EDGE)):
        t = [x, y, x + w, y + d]
        clear = t[2] + gap <= b[0] or b[2] + gap <= t[0] or t[3] + gap <= b[1] or b[3] + gap <= t[1]
        if clear and not _touches(t, radius):
            return x + 5, y + 5   # the tower and its brim sit inside the kept room
    return None


def _touches(b, radius):
    c = PLATE / 2
    dx, dy = max(b[0] - c, 0, c - b[2]), max(b[1] - c, 0, c - b[3])
    return dx * dx + dy * dy < radius * radius


def pieces(tris):
    """Separate pieces on the plate: footprints [x0, y0, x1, y1] of groups of disconnected shells.

    Shells whose footprints overlap (a hollow's inner wall, raised letters) count as one piece."""
    if not len(tris):
        return []
    _, vid = np.unique(np.round(tris.reshape(-1, 3), 4), axis=0, return_inverse=True)
    vid = vid.reshape(-1, 3)
    lab = np.arange(vid.max() + 1)
    while True:   # label propagation with pointer jumping: each shell ends with one label
        m = lab[vid].min(axis=1)
        new = lab.copy()
        np.minimum.at(new, vid.ravel(), np.repeat(m, 3))
        new = new[new]
        if np.array_equal(new, lab):
            break
        lab = new
    tl = lab[vid[:, 0]]
    boxes = []
    for l in np.unique(tl):
        xy = tris[tl == l][:, :, :2].reshape(-1, 2)
        boxes.append([xy[:, 0].min(), xy[:, 1].min(), xy[:, 0].max(), xy[:, 1].max()])
    merged = True
    while merged:   # merge overlapping footprints
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return [[float(v) for v in b] for b in boxes]


def shift(tris, dx, dy):
    """Copy of tris moved by dx, dy with its base on z 0."""
    out = tris.copy()
    out[:, :, 0] += dx
    out[:, :, 1] += dy
    out[:, :, 2] -= tris[:, :, 2].min()
    return out


def sliced_objects(path):
    """Footprints [x0, y0, x1, y1] of each object of a sliced .gcode.3mf (no brim); [] if unreadable."""
    try:
        with zipfile.ZipFile(path) as z:
            return [o["bbox"] for o in json.loads(z.read("Metadata/plate_1.json")).get("bbox_objects", [])]
    except Exception:
        return []


def sliced_names(path):
    """Object names of a sliced .gcode.3mf ("wipe_tower" is a multi-color prime tower); [] if unreadable."""
    try:
        with zipfile.ZipFile(path) as z:
            return [o.get("name") for o in json.loads(z.read("Metadata/plate_1.json")).get("bbox_objects", [])]
    except Exception:
        return []


def sliced_bbox(path):
    """Footprint [x0, y0, x1, y1] of a sliced .gcode.3mf, brim included; None if unreadable."""
    try:
        with zipfile.ZipFile(path) as z:
            return json.loads(z.read("Metadata/plate_1.json")).get("bbox_all")
    except Exception:
        return None


def next_start(state_dir):
    try:
        return int(open(os.path.join(state_dir, "slice_spot")).read().strip()) % len(SPOTS)
    except (OSError, ValueError):
        return 0


def save_start(state_dir, i):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "slice_spot"), "w") as f:
        f.write(str(i))
