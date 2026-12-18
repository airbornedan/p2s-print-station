"""Plate wear map: how often each 2 mm cell of each plate side has had a first layer on it.

start.py records each started print: its first-layer footprint (parts, brims, supports, prime tower) on the
plate side it read. The purge line is in the start G-code, before the first layer, so it never counts.
PETG counts 2 uses, other filaments 1. Config worn_spots seeds wear from before tracking when the store is made.
slice.py places a part where the cells under it have the least use.
Store: platemap.db in state_dir, one row per job, so a wrong row can be deleted and the map rebuilt;
a new plate side starts over with `reset`.
    python3 platemap.py show [side]                 uses per side
    python3 platemap.py add <file.gcode.3mf> <side> record a print by hand
    python3 platemap.py reset <side>                new plate: that side starts over
    python3 platemap.py png <side> <out.png>        the map as a picture
Plate mm, origin front-left, as in the sliced G-code."""
import math, os, re, sqlite3, sys, time, zipfile

import numpy as np

PLATE, CELL = 256, 2
N = PLATE // CELL
PETG_WEIGHT = 2


def worn():
    """{side: ((x, y) mm, radius mm, uses)} from config worn_spots: wear from before tracking started."""
    import siteconf
    return {int(w["side"]): (tuple(w["center"]), w["radius_mm"], w["uses"]) for w in siteconf.get("worn_spots") or []}

_NUM = re.compile(r"([XYZEIJF])(-?\d*\.?\d+)")


# ---- first-layer footprint -------------------------------------------------------------------

def _arc(x0, y0, x1, y1, i, j, cw):
    """Points every 0.5 mm along a G2 (cw) / G3 arc from (x0, y0) to (x1, y1), center offset (i, j)."""
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    sweep = a1 - a0
    if cw and sweep >= 0:
        sweep -= 2 * math.pi
    elif not cw and sweep <= 0:
        sweep += 2 * math.pi
    n = max(2, int(abs(sweep) * r / 0.5) + 1)
    t = a0 + sweep * np.linspace(0, 1, n)
    return np.stack([cx + r * np.cos(t), cy + r * np.sin(t)], axis=1)


def _line(x0, y0, x1, y1):
    n = max(2, int(math.hypot(x1 - x0, y1 - y0) / 0.5) + 1)
    s = np.linspace(0, 1, n)
    return np.stack([x0 + (x1 - x0) * s, y0 + (y1 - y0) * s], axis=1)


def footprint_gcode(text):
    """N x N bool mask [x cell, y cell] of the cells the first layer extrudes on."""
    mask = np.zeros((N, N), bool)
    x = y = 0.0
    absolute = True
    layer = 0
    for raw in text.split("\n"):
        if raw.startswith("; CHANGE_LAYER"):
            layer += 1
            if layer > 1:
                break
            continue
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        cmd = line.split()[0]
        if cmd == "G90":
            absolute = True
        elif cmd == "G91":
            absolute = False
        elif cmd == "G92":
            v = dict(_NUM.findall(line))
            x, y = float(v.get("X", x)), float(v.get("Y", y))
        elif cmd in ("G0", "G1", "G2", "G3"):
            v = {k: float(n) for k, n in _NUM.findall(line)}
            nx = (v["X"] if absolute else x + v["X"]) if "X" in v else x
            ny = (v["Y"] if absolute else y + v["Y"]) if "Y" in v else y
            if layer == 1 and v.get("E", 0) > 0 and (nx, ny) != (x, y):
                pts = (_arc(x, y, nx, ny, v.get("I", 0), v.get("J", 0), cmd == "G2") if cmd in ("G2", "G3")
                       else _line(x, y, nx, ny))
                c = np.floor(pts / CELL).astype(int)
                c = c[(c >= 0).all(axis=1) & (c < N).all(axis=1)]
                mask[c[:, 0], c[:, 1]] = True
            x, y = nx, ny
    return mask


def footprint(path, plate=1):
    with zipfile.ZipFile(path) as z:
        return footprint_gcode(z.read("Metadata/plate_%d.gcode" % plate).decode(errors="replace"))


def materials(path):
    """Filament types used in a sliced .gcode.3mf, e.g. ['PETG']; [] if unreadable."""
    try:
        info = zipfile.ZipFile(path).read("Metadata/slice_info.config").decode()
    except Exception:
        return []
    return re.findall(r'<filament id="\d+"[^>]*\btype="([^"]*)"', info)


def weight(types):
    return PETG_WEIGHT if any("PETG" in t.upper() for t in types) else 1


# ---- store -----------------------------------------------------------------------------------

def _worn_mask(center, radius):
    c = (np.arange(N) + 0.5) * CELL
    gx, gy = np.meshgrid(c, c, indexing="ij")
    return (gx - center[0]) ** 2 + (gy - center[1]) ** 2 <= radius * radius


def connect(path=None):
    if path is None:
        import siteconf
        d = siteconf.path("state_dir")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "platemap.db")
    db = sqlite3.connect(path)
    db.execute("create table if not exists jobs (id integer primary key, ts real, side integer, name text, "
               "material text, weight integer, cells blob)")
    if not db.execute("select count(*) from jobs").fetchone()[0]:
        for side, (center, radius, uses) in worn().items():
            db.execute("insert into jobs (ts, side, name, material, weight, cells) values (?, ?, ?, ?, ?, ?)",
                       (time.time(), side, "worn center (before tracking)", "", uses,
                        np.packbits(_worn_mask(center, radius)).tobytes()))
    db.commit()
    return db


def add(db, side, mask, name, types):
    w = weight(types)
    db.execute("insert into jobs (ts, side, name, material, weight, cells) values (?, ?, ?, ?, ?, ?)",
               (time.time(), side, name, ",".join(types), w, np.packbits(mask).tobytes()))
    db.commit()
    return w


def record(path, side, name=None, db=None):
    """Add a sliced file's first layer to plate side `side`. Returns (cells, weight)."""
    mask = footprint(path)
    types = materials(path)
    w = add(db or connect(), side, mask, name or os.path.basename(path).replace(".gcode.3mf", ""), types)
    return int(mask.sum()), w


def reset(db, side):
    db.execute("insert into jobs (ts, side, name, material, weight, cells) values (?, ?, 'RESET', '', 0, NULL)",
               (time.time(), side))
    db.commit()


def _rows(db, side):
    last = db.execute("select max(id) from jobs where side = ? and name = 'RESET'", (side,)).fetchone()[0] or 0
    return db.execute("select weight, cells from jobs where side = ? and id > ? and cells is not null",
                      (side, last)).fetchall()


def counts(db, side):
    """N x N float array: weighted uses of each cell of a side since its last reset."""
    out = np.zeros((N, N))
    for w, cells in _rows(db, side):
        out += w * np.unpackbits(np.frombuffer(cells, np.uint8))[:N * N].reshape(N, N)
    return out


def jobs(db, side):
    last = db.execute("select max(id) from jobs where side = ? and name = 'RESET'", (side,)).fetchone()[0] or 0
    return db.execute("select count(*) from jobs where side = ? and id > ? and cells is not null "
                      "and name != 'worn center (before tracking)'", (side, last)).fetchone()[0]


def last_side(db):
    r = db.execute("select side from jobs where name not in ('RESET', 'worn center (before tracking)') "
                   "order by id desc limit 1").fetchone()
    return r[0] if r else None


# ---- placement -------------------------------------------------------------------------------

def mesh_mask(tris, grow=2):
    """Bool mask [x cell, y cell] of a mesh's plate contact (faces at its lowest z), grown by `grow` cells
    for a brim; its cell (0, 0) sits at the footprint's bbox corner minus `grow` cells."""
    z0 = tris[:, :, 2].min()
    low = tris[(tris[:, :, 2] <= z0 + 0.3).all(axis=1)]
    xy = tris[:, :, :2].reshape(-1, 2)
    x0, y0 = xy.min(axis=0)
    w, h = xy.max(axis=0) - (x0, y0)
    m = np.zeros((int(math.ceil(w / CELL)) + 1, int(math.ceil(h / CELL)) + 1), bool)
    for t in low[:, :, :2] - (x0, y0):
        lo = np.floor(t.min(axis=0) / CELL).astype(int)
        hi = np.floor(t.max(axis=0) / CELL).astype(int)
        cx, cy = np.meshgrid(np.arange(lo[0], hi[0] + 1), np.arange(lo[1], hi[1] + 1), indexing="ij")
        px, py = (cx + 0.5) * CELL, (cy + 0.5) * CELL
        (ax, ay), (bx, by), (qx, qy) = t
        d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by)
        d2 = (px - qx) * (by - qy) - (bx - qx) * (py - qy)
        d3 = (px - ax) * (qy - ay) - (qx - ax) * (py - ay)
        inside = ~(((d1 < 0) | (d2 < 0) | (d3 < 0)) & ((d1 > 0) | (d2 > 0) | (d3 > 0)))
        m[cx[inside], cy[inside]] = True
        v = np.floor(t / CELL).astype(int)            # thin slivers: their corners' cells
        m[v[:, 0], v[:, 1]] = True
    if not low.size:
        m[:] = True
    g = np.zeros((m.shape[0] + 2 * grow, m.shape[1] + 2 * grow), bool)
    for dx in range(2 * grow + 1):
        for dy in range(2 * grow + 1):
            g[dx:dx + m.shape[0], dy:dy + m.shape[1]] |= m
    return g, (float(x0), float(y0), float(w), float(h))


def best_spot(tris, use, radius=0, edge=8, prefer=None):
    """Footprint center (mm) on the plate where the cells under the part have the least use, the part EDGE
    mm inside the plate and clear of the center circle; ties go to the spot nearest `prefer`.
    Returns ((cx, cy), wear under it) or (None, None) if the part doesn't fit."""
    import placement
    m, (x0, y0, w, h) = mesh_mask(tris)
    grow = (m.shape[0] - int(math.ceil(w / CELL)) - 1) // 2
    if m.shape[0] > N or m.shape[1] > N:
        return None, None
    pad = np.zeros((N, N))
    pad[:m.shape[0], :m.shape[1]] = m
    # score[ox, oy] = sum(mask * use shifted by (ox, oy)); valid offsets never wrap
    score = np.fft.irfft2(np.fft.rfft2(use) * np.conj(np.fft.rfft2(pad)), s=(N, N))
    best = None
    for ox in range(N - m.shape[0] + 1):
        bx = (ox + grow) * CELL                      # the part's bbox corner, mm
        if bx < edge or bx + w > PLATE - edge:
            continue
        for oy in range(N - m.shape[1] + 1):
            by = (oy + grow) * CELL
            if by < edge or by + h > PLATE - edge:
                continue
            if radius and placement._touches([bx, by, bx + w, by + h], radius):
                continue
            c = (bx + w / 2, by + h / 2)
            s = round(max(score[ox, oy], 0), 3)
            d = math.hypot(c[0] - prefer[0], c[1] - prefer[1]) if prefer else 0
            if best is None or (s, d) < best[0]:
                best = ((s, d), c)
    return (best[1], best[0][0]) if best else (None, None)


# ---- picture ---------------------------------------------------------------------------------

def _scale(db):
    """Use level drawn full red: twice the average of the used cells over every side (at least 2)."""
    vals = [counts(db, s) for s in range(1, 7)]
    used = np.concatenate([v[v > 0] for v in vals]) if vals else np.zeros(0)
    seeded = sum(u for _, _, u in worn().values())
    used = used[used < seeded] if used.size else used     # the seeded worn center doesn't set the scale
    return max(2.0, 2 * float(used.mean())) if used.size else 2.0


def png(db, side, px=3):
    """PNG bytes: back of the plate at the top, front (door) at the bottom; dark = never used,
    green -> yellow -> red = light -> average -> heavy (red = twice the average or more)."""
    from io import BytesIO
    from PIL import Image
    c = counts(db, side)
    t = np.clip(c / _scale(db), 0, 1)
    stops = np.array([[62, 207, 107], [255, 176, 32], [255, 93, 93]], float)
    k = np.clip(t * 2, 0, 1)[..., None]
    k2 = np.clip(t * 2 - 1, 0, 1)[..., None]
    rgb = np.where(t[..., None] <= 0.5, stops[0] + (stops[1] - stops[0]) * k, stops[1] + (stops[2] - stops[1]) * k2)
    rgb[c == 0] = (43, 50, 61)
    img = rgb.transpose(1, 0, 2)[::-1].astype(np.uint8)   # rows = y, back (high y) at the top
    out = BytesIO()
    Image.fromarray(img).resize((N * px, N * px), Image.NEAREST).save(out, "PNG")
    return out.getvalue()


def summary(db):
    out = []
    for s in range(1, 7):
        c = counts(db, s)
        out.append({"side": s, "jobs": jobs(db, s), "used_pct": round(100 * float((c > 0).mean()), 1),
                    "max": float(c.max())})
    return out


def main():
    a = sys.argv[1:]
    if not a or a[0] not in ("show", "add", "reset", "png"):
        sys.exit(__doc__)
    db = connect()
    if a[0] == "show":
        for r in summary(db):
            if len(a) < 2 or int(a[1]) == r["side"]:
                print("side %d: %d prints, %.1f%% of the plate used, busiest cell %g uses"
                      % (r["side"], r["jobs"], r["used_pct"], r["max"]))
    elif a[0] == "add":
        cells, w = record(a[1], int(a[2]), db=db)
        print("side %s: +%d cells x%d" % (a[2], cells, w))
    elif a[0] == "reset":
        reset(db, int(a[1]))
        print("side %s starts over" % a[1])
    else:
        with open(a[2], "wb") as f:
            f.write(png(db, int(a[1])))
        print("wrote", a[2])


if __name__ == "__main__":
    main()
