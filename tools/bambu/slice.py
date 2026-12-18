"""Slice one or more STLs into a .gcode.3mf with the station's slicer and profiles; stop on a slicer warning.

    python3 slice.py part.stl[@N] [part2.stl[@N] ...] out.gcode.3mf --supports off|tree|slim|plate
                     [--brim auto|outer|none] [--nozzle 0.4] [--quality "0.20mm Standard @BBL P2S"]
                     [--filament "Generic PLA @BBL P2S" ...]
                     [--allow-warnings] [--place X,Y | --keep-position] [--side N] [--allow-center] [--one-object]
                     [--cold auto|on|off] [--block part.stl=blocker.stl ...]

--supports is required: the choice is made on purpose, never by default. If the slicer warns (e.g. "floating
cantilever ... enable support generation") no file is written and the exit status is 2, unless
--allow-warnings. Prints grams, minutes and any warnings.

Placement: by default the part goes where the plate wear map (platemap.py) shows the least use under it,
for plate side --side N (default: the side of the last recorded print); with no map, or on an unused plate,
it goes to a quadrant (the next quadrant each time), which also breaks ties. --place X,Y puts the footprint's center at plate
mm X,Y (origin front-left); --keep-position slices the STL where it is. Only a part too big to keep off
the center is left to the slicer's auto-arrange. A slice whose footprint (brim included) touches the
center circle (centre_keepout_mm, 30 mm radius) when it could fit beside it is refused unless
--allow-center.

Skippable parts: each STL is one part, sliced as its own labelled object, so a part that fails mid-print
can be skipped. Give a plate of several parts as one STL per part, laid out where they go; they move
together as one block (or stay put with --keep-position). An STL holding several separate pieces is
refused (they could not be skipped one at a time) unless --one-object; a slice whose parts can't be
skipped is refused.

Multi-color: part.stl@N prints that STL with filament N (1, 2, ...; a part without @N uses filament 1). All
the STLs then become one object with one part per STL, as Bambu Studio's "load as a single object with multiple
parts", so they keep their layout and stacking. --filament, repeated, gives filament 1, 2, ... in order
(missing ones repeat the last). A prime tower goes in a free plate corner. The object can only be skipped as a
whole. start.py maps each filament to its AMS slot.

Support blockers: --block part.stl=blocker.stl keeps supports out of the blocker's volume on that part (e.g. a
groove that must stay clean). Draw the blocker in the part STL's own coordinates; it moves with the part.
Repeat for more parts. Not with multi-color.

Cold room (--cold auto, the default): when the room by the printer is below cold_room_c (siteconf, 18 C; read
from the idle bed, see ambient.py) the print warms the enclosure first (bed held at its first-layer temperature
for SOAK_MIN minutes before the start sequence goes on) and cools less: PETG part fan capped at 40%, off for the
first 5 layers, bed +8 C (up to 80); PLA keeps its part fan but loses the auxiliary (chamber) fan and the
part fan stays off for the first 2 layers. --cold on/off forces it.
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, zipfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ambient  # noqa: E402
import placement  # noqa: E402
import parts  # noqa: E402  (print_station/, on the path via placement)
import siteconf  # noqa: E402
import slicecheck  # noqa: E402
from estimate import flatten  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", metavar="part.stl ... out.gcode.3mf")
    ap.add_argument("--supports", required=True, choices=("off", "tree", "slim", "plate"))
    ap.add_argument("--brim", default="auto", choices=("auto", "outer", "none"))
    ap.add_argument("--nozzle", default="0.4")
    ap.add_argument("--quality")
    ap.add_argument("--filament", action="append", default=[],
                    help="filament profile; repeat for filament 1, 2, ... of a multi-color print")
    ap.add_argument("--allow-warnings", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a process or filament setting (filament: every filament), e.g. --set textured_plate_temp=60 (repeatable)")
    ap.add_argument("--keep-position", action="store_true",
                    help="slice the STL where it is (plate mm, origin front-left)")
    ap.add_argument("--place", metavar="X,Y", help="put the footprint's center at plate mm X,Y (origin front-left)")
    ap.add_argument("--side", type=int, choices=range(1, 7), metavar="N",
                    help="plate side to place for (wear map); default: the side of the last recorded print")
    ap.add_argument("--allow-center", action="store_true", help="allow a footprint on the worn plate center")
    ap.add_argument("--one-object", action="store_true",
                    help="allow an STL of several separate pieces (sliced as one part that can't be skipped)")
    ap.add_argument("--block", action="append", default=[], metavar="PART.stl=BLOCKER.stl",
                    help="support blocker for one part, in the part STL's coordinates (repeatable)")
    ap.add_argument("--cold", default="auto", choices=("auto", "on", "off"),
                    help="cold-room mode: enclosure soak and less cooling (auto: room below cold_room_c)")
    a = ap.parse_args()
    if len(a.files) < 2:
        ap.error("give at least one STL and the output file")
    a.out = a.files[-1]
    stls, slots = part_filaments(a.files[:-1])
    multi = any(slots)
    if len(a.filament) > 1 and not multi:
        sys.exit("several --filament: mark each part's filament with part.stl@N")
    blocks = {}
    for kv in a.block:
        part, _, blocker = kv.partition("=")
        if part not in stls or not blocker:
            sys.exit("--block %s: give part.stl=blocker.stl, with part.stl one of the parts being sliced" % kv)
        if not os.path.isfile(blocker):
            sys.exit("--block: no such file %s" % blocker)
        blocks.setdefault(part, []).append(blocker)
    if blocks and multi:
        sys.exit("--block doesn't work with multi-color parts")
    meshes = [placement.load_tris(f) for f in stls]
    for f, tris in zip(stls, meshes):
        n = len(placement.pieces(tris))
        if n > 1 and not (a.one_object or multi):
            sys.exit("not sliced: %s holds %d separate pieces; give each part its own STL so a failed part can be "
                     "skipped (--one-object to slice it as one part)" % (f, n))
    suffix = "" if a.nozzle == "0.4" else " %s nozzle" % a.nozzle
    machine = "Bambu Lab P2S %s nozzle" % a.nozzle
    quality = a.quality or ("0.20mm Standard @BBL P2S" + suffix)
    names = a.filament or ["Generic PLA @BBL P2S" + suffix]
    if multi:
        slots = [n or 1 for n in slots]
        names += names[-1:] * (max(slots) - len(names))
    filament = names[0]
    prof = flatten(machine, quality, filament)
    with open(os.path.join(prof, quality + ".json")) as f:
        proc = json.load(f)
    proc.update(curr_bed_type="Textured PEI Plate", enable_support="0")
    if a.supports != "off":
        proc.update(enable_support="1", support_type="tree(auto)",
                    support_on_build_plate_only="1" if a.supports == "plate" else "0")
        if a.supports == "slim":
            proc.update(support_style="tree_slim")
    if a.brim == "outer":
        proc.update(brim_type="outer_only", brim_width="5")   # before --set, so --set brim_width wins
    elif a.brim == "none":
        proc.update(brim_type="no_brim")
    fil_set = {}
    for kv in a.set:
        k, _, v = kv.partition("=")
        if k in proc:
            proc[k] = v
        else:
            fil_set[k] = v   # a filament setting (e.g. textured_plate_temp), checked once the filaments load
    fils = []
    for name in names[:max(slots) if multi else 1]:
        with open(os.path.join(flatten(machine, quality, name), name + ".json")) as f:
            fils.append(json.load(f))
        if multi and not fils[-1].get("filament_colour"):
            # Without a color the slicer can't group the filaments ("can not be placed in the right nozzle").
            # Preview only: the print's colors come from the AMS slots start.py maps.
            fils[-1]["filament_colour"] = [PREVIEW[(len(fils) - 1) % len(PREVIEW)]]
    # Site defaults per filament profile (config.toml [filament_overrides."<profile>"]): filament keys go into
    # that filament, process keys (filament 1's only, the process is shared) into the process; --set wins.
    set_keys = {kv.partition("=")[0] for kv in a.set}
    overrides = siteconf.get("filament_overrides") or {}
    for i, (name, fil) in enumerate(zip(names, fils)):
        applied = []
        for k, v in (overrides.get(name) or {}).items():
            if k in set_keys:
                continue
            target = fil if k in fil else proc if i == 0 and k in proc else None
            if target is None:
                print("override ignored: %s (%s)" % (k, name))
                continue
            cur = target.get(k)
            target[k] = [str(v)] * len(cur) if isinstance(cur, list) else str(v)
            applied.append("%s=%s" % (k, v))
        if applied:
            print("filament %d overrides (config): %s" % (i + 1, ", ".join(applied)))
    for k, v in fil_set.items():
        if k not in fils[0]:
            sys.exit("unknown process or filament setting: %s" % k)
        for fil in fils:
            fil[k] = [v] if isinstance(fil.get(k), list) else v
    with open(os.path.join(prof, machine + ".json")) as f:
        mach = json.load(f)
    cold, why = cold_mode(a.cold)
    print(why)
    if cold:
        print(make_cold(fils[0], mach))
        for fil in fils[1:]:
            make_cold(fil, dict(mach))   # the enclosure soak goes into the machine start G-code once
    radius = siteconf.get("centre_keepout_mm") or 0
    state = siteconf.path("state_dir")
    with tempfile.TemporaryDirectory() as tmp:
        pj, out = os.path.join(tmp, "process.json"), os.path.join(tmp, "out.gcode.3mf")
        fjs, mj = [os.path.join(tmp, "filament%d.json" % (i + 1)) for i in range(len(fils))], os.path.join(tmp, machine + ".json")
        for path, data in list(zip(fjs, fils)) + [(mj, mach)]:
            with open(path, "w") as f:
                json.dump(data, f)
        models, arrange, next_spot = [os.path.abspath(f) for f in stls], "1", None
        block = np.concatenate(meshes)
        footprint = placement.bbox(block)
        if a.keep_position:
            arrange = "0"
        else:
            if a.place:
                x, _, y = a.place.partition(",")
                spot = (float(x), float(y))
            else:
                spot, next_spot = placement.pick_spot(block, radius, placement.next_start(state))
                spot = wear_spot(block, radius, spot, a.side) or spot
            if spot:
                x0, y0, x1, y1 = placement.bbox(block)
                dx, dy = spot[0] - (x0 + x1) / 2, spot[1] - (y0 + y1) / 2
                if not placement.on_plate([x0 + dx, y0 + dy, x1 + dx, y1 + dy]):
                    sys.exit("parts run off the plate at %g,%g" % spot)
                models, arrange = [], "0"
                moved_blocks = {}
                footprint = [x0 + dx, y0 + dy, x1 + dx, y1 + dy]
                for i, (f, tris) in enumerate(zip(stls, meshes)):
                    d = os.path.join(tmp, "p%d" % i)   # own folder: the file name is the part's name
                    os.mkdir(d)
                    models.append(os.path.join(d, os.path.basename(f)))
                    # Parts of one multi-color object keep their heights; separate objects each sit on the plate.
                    moved = placement.shift(tris, dx, dy)
                    if multi:
                        moved[:, :, 2] = tris[:, :, 2] - block[:, :, 2].min()
                    placement.write_stl(models[-1], moved)
                    for j, bf in enumerate(blocks.get(f, [])):
                        bp = os.path.join(d, "blocker%d_%s" % (j, os.path.basename(bf)))
                        placement.write_stl(bp, placement.shift(placement.load_tris(bf), dx, dy))
                        moved_blocks.setdefault(models[-1], []).append(bp)
            elif blocks:
                sys.exit("--block needs the parts placed: lay them out and use --keep-position, or --place X,Y")
            elif len(stls) > 1 or multi:
                sys.exit("parts too big as a block to keep off the plate center; lay them out and use --keep-position")
            else:
                print("too big to keep off the plate center; the slicer arranges it")
        cmd = [siteconf.path("appimage"), "--slice", "0", "--arrange", arrange, "--orient", "0",
               "--load-settings", "%s;%s" % (mj, pj), "--load-filaments", ";".join(fjs), "--export-3mf", out]
        if multi:
            tower = placement.tower_spot(footprint, radius)
            if tower is None:
                sys.exit("no free plate corner for the prime tower; make the layout smaller")
            proc.update(wipe_tower_x=[str(tower[0])], wipe_tower_y=[str(tower[1])])
            asm = os.path.join(tmp, "assemble.json")
            with open(asm, "w") as f:
                json.dump(assemble_list(models, slots, os.path.basename(a.out)), f)
            cmd += ["--load-assemble-list", asm]
        elif blocks:
            # Each part is its own object (assemble index i+1); its blockers join it as support_blocker volumes.
            asm = os.path.join(tmp, "assemble.json")
            if a.keep_position:
                moved_blocks = {os.path.abspath(f): [os.path.abspath(b) for b in blocks.get(f, [])] for f in stls}
            with open(asm, "w") as f:
                json.dump(blocker_list(models, moved_blocks, os.path.basename(a.out)), f)
            cmd += ["--load-assemble-list", asm]
        else:
            cmd += models
        with open(pj, "w") as f:
            json.dump(proc, f)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=tmp)
        warns, err = slicecheck.read_result(os.path.join(tmp, "result.json"))
        if err or not os.path.isfile(out):
            sys.exit("slice failed: %s %s" % (err or "", (r.stderr or r.stdout).strip()[-300:]))
        with open(os.path.join(tmp, "result.json")) as f:
            plate = json.load(f)["sliced_plates"][0]
        grams = sum(x.get("total_used_g", 0) for x in plate.get("filaments", []))
        print("%.1f g, %d min, supports %s" % (grams, round(plate.get("total_predication", 0) / 60), a.supports))
        if multi:
            used = {int(x.get("id", 0)): x.get("total_used_g", 0) for x in plate.get("filaments", [])}
            for i, name in enumerate(names[:len(fils)], 1):
                parts_on = [os.path.basename(f) for f, n in zip(stls, slots) if n == i]
                print("filament %d (%s): %.1f g: %s" % (i, name, used.get(i, 0), ", ".join(parts_on) or "unused"))
        for w in warns:
            print("SLICER WARNING:", w)
        if warns and not a.allow_warnings:
            sys.exit("not written: fix the warning (supports/orientation) or pass --allow-warnings")
        b = placement.sliced_bbox(out)
        if b:
            print("on the plate: x %.0f-%.0f, y %.0f-%.0f mm (brim included; origin front-left)" % (b[0], b[2], b[1], b[3]))
        if blocks:
            name_objects(out, ["%s" % os.path.basename(m) for m in models])
        found = parts.read_parts(out) or []
        if multi:
            names = placement.sliced_names(out)
            if len([n for n in names if n != "wipe_tower"]) != 1:
                sys.exit("not written: expected one multi-color object, found %s" % (names or "none"))
            print("one object, %d parts (skippable only as a whole)" % len(stls))
        elif len(stls) > 1:
            if len(found) != len(stls):
                sys.exit("not written: %d parts but %d skippable objects in the slice" % (len(stls), len(found)))
            print("skippable parts:", ", ".join(p["name"] for p in found))
        objs = placement.sliced_objects(out) if len(stls) > 1 else [b]   # multi-color: object and prime tower
        pad = 0 if a.brim == "none" or len(stls) == 1 else 5   # object boxes leave out a brim
        centre = any(placement.centre_problem([o[0] - pad, o[1] - pad, o[2] + pad, o[3] + pad],
                                              placement.PLATE, radius) for o in objs if o)
        if centre and not a.allow_center:
            sys.exit("not written: the print sits on the worn plate center (within %d mm); "
                     "use --place X,Y, or --allow-center to override" % radius)
        if next_spot is not None:
            placement.save_start(state, next_spot)
        shutil.copyfile(out, a.out)
        print("wrote", a.out)


def wear_spot(block, radius, prefer, side):
    """Least-used spot for the part on a plate side (platemap.py); None if no prints are recorded or it fails."""
    try:
        import platemap
        db = platemap.connect()
        given = side
        side = side or platemap.last_side(db)
        if not side:
            print("plate map: no prints recorded yet; quadrant placement")
            return None
        spot, wear = platemap.best_spot(block, platemap.counts(db, side), radius, placement.EDGE, prefer)
        if spot is None:
            return None
        print("plate map: placed for side %d%s; %g uses under the part"
              % (side, "" if given else " (last printed; pass --side N if the plate was swapped)", wear))
        return spot
    except Exception as exc:
        print("plate map: skipped (%s)" % exc)
        return None


def part_filaments(args):
    """(stl paths, filament numbers): part.stl@N gives N, a bare part.stl None."""
    stls, slots = [], []
    for arg in args:
        m = re.fullmatch(r"(.+\.stl)@(\d+)", arg, re.I)
        if m and int(m.group(2)) < 1:
            sys.exit("filament numbers start at 1: %s" % arg)
        stls.append(m.group(1) if m else arg)
        slots.append(int(m.group(2)) if m else None)
    return stls, slots


def assemble_list(models, slots, name):
    """Bambu Studio --load-assemble-list: the models as parts of one object (a shared assemble_index above 0;
    0 means "don't merge"), each on its filament, kept where they are."""
    return {"plates": [{"plate_name": name, "need_arrange": False, "objects": [
        {"path": m, "count": 1, "filaments": [n], "assemble_index": [1], "pos_x": [0], "pos_y": [0], "pos_z": [0]}
        for m, n in zip(models, slots)]}]}


def blocker_list(models, blockers, name):
    """--load-assemble-list for separate parts (one object each, kept in place) with support blockers merged
    into their parts."""
    objs = []
    for i, m in enumerate(models, 1):
        objs.append({"path": m, "count": 1, "filaments": [1], "assemble_index": [i],
                     "pos_x": [0], "pos_y": [0], "pos_z": [0]})
        for b in blockers.get(m, []):
            objs.append({"path": b, "count": 1, "filaments": [1], "assemble_index": [i], "subtype": "support_blocker",
                         "pos_x": [0], "pos_y": [0], "pos_z": [0]})
    return {"plates": [{"plate_name": name, "need_arrange": False, "objects": objs}]}


def name_objects(path, names):
    """Rename the slicer's merged objects (assemble_1, assemble_2, ...) to their parts' file names, in place."""
    swap = lambda text: re.sub(r"assemble_(\d+)", lambda m: names[int(m.group(1)) - 1]
                               if 0 < int(m.group(1)) <= len(names) else m.group(0), text)
    tmp = path + ".tmp"
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in ("Metadata/model_settings.config", "Metadata/slice_info.config",
                                 "Metadata/plate_1.json", "3D/3dmodel.model"):
                data = swap(data.decode("utf-8")).encode("utf-8")
            zout.writestr(item, data)
    os.replace(tmp, path)


PREVIEW = ["#2E8B57", "#C0C0C0", "#202020", "#B22222", "#F0E68C", "#4682B4", "#8B4513", "#FFFFFF"]
SOAK_MIN = 10
BED_LINE = "M140 S[bed_temperature_initial_layer_single] ; heat heatbed first\n"


def cold_mode(choice, room=None):
    """(on?, message) for --cold auto|on|off; room (C) is read from the printer when auto and not given."""
    if choice != "auto":
        return choice == "on", "cold-room mode %s (forced)" % choice
    limit = siteconf.get("cold_room_c")
    room = ambient.room_temp() if room is None else room
    if room is None:
        return False, "cold-room mode off: room temperature unknown (bed warm or printer unreachable); --cold on forces it"
    return room < limit, "room %.0f C: cold-room mode %s" % (room, "on" if room < limit else "off")


def make_cold(fil, mach):
    """Change the flattened filament and machine settings in place for a cold room; returns a summary."""
    kind = (fil.get("filament_type") or ["PLA"])[0].upper()
    first = lambda k: int(float(fil[k][0]))
    if kind.startswith("PETG"):
        bed = min(first("textured_plate_temp_initial_layer") + 8, 80)
        fil.update(fan_max_speed=[str(min(first("fan_max_speed"), 40))],
                   fan_min_speed=[str(min(first("fan_min_speed"), 15))],
                   close_fan_the_first_x_layers=[str(max(first("close_fan_the_first_x_layers"), 5))],
                   textured_plate_temp=[str(max(first("textured_plate_temp"), bed))],
                   textured_plate_temp_initial_layer=[str(bed)])
        change = "PETG: part fan 15-40%%, off for 5 layers, bed %d C" % bed
    else:
        fil.update(additional_cooling_fan_speed=["0"],
                   close_fan_the_first_x_layers=[str(max(first("close_fan_the_first_x_layers"), 2))])
        change = "%s: auxiliary fan off, part fan off for 2 layers" % kind
    gcode = mach.get("machine_start_gcode", "")
    i = gcode.find(BED_LINE)
    if i < 0:
        sys.exit("cold-room mode: the start G-code changed; can't add the enclosure soak")
    soak = ("M190 S[bed_temperature_initial_layer_single] ; cold room: wait for the bed\n"
            + "M400 S60 ; cold room: enclosure soak\n" * SOAK_MIN)
    i += len(BED_LINE)
    mach["machine_start_gcode"] = gcode[:i] + soak + gcode[i:]
    return "cold-room mode: %d min enclosure soak; %s" % (SOAK_MIN, change)


if __name__ == "__main__":
    main()
