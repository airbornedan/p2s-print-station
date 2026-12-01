"""Slice one or more STLs into a .gcode.3mf with the station's slicer and profiles; stop on a slicer warning.

    python3 slice.py part.stl [part2.stl ...] out.gcode.3mf --supports off|tree|slim|plate [--brim auto|outer|none]
                     [--nozzle 0.4] [--quality "0.20mm Standard @BBL P2S"] [--filament "Generic PLA @BBL P2S"]
                     [--allow-warnings] [--place X,Y | --keep-position] [--allow-center] [--one-object]
                     [--cold auto|on|off]

--supports is required: the choice is made on purpose, never by default. If the slicer warns (e.g. "floating
cantilever ... enable support generation") no file is written and the exit status is 2, unless
--allow-warnings. Prints grams, minutes and any warnings.

Placement: the plate's center is worn and parts printed there can come loose, so by default the part goes
to a quadrant beside it (the next quadrant each time). --place X,Y puts the footprint's center at plate
mm X,Y (origin front-left); --keep-position slices the STL where it is. Only a part too big to keep off
the center is left to the slicer's auto-arrange. A slice whose footprint (brim included) touches the
center circle (centre_keepout_mm, 30 mm radius) when it could fit beside it is refused unless
--allow-center.

Skippable parts: each STL is one part, sliced as its own labelled object, so a part that fails mid-print
can be skipped. Give a plate of several parts as one STL per part, laid out where they go; they move
together as one block (or stay put with --keep-position). An STL holding several separate pieces is
refused (they could not be skipped one at a time) unless --one-object; a slice whose parts can't be
skipped is refused.

Cold room (--cold auto, the default): when the room by the printer is below cold_room_c (siteconf, 18 C; read
from the idle bed, see ambient.py) the print warms the enclosure first (bed held at its first-layer temperature
for SOAK_MIN minutes before the start sequence goes on) and cools less: PETG part fan capped at 40%, off for the
first 5 layers, bed +8 C (up to 80); PLA keeps its part fan but loses the auxiliary (chamber) fan and the
part fan stays off for the first 2 layers. --cold on/off forces it.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile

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
    ap.add_argument("--filament")
    ap.add_argument("--allow-warnings", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a process setting, e.g. --set sparse_infill_density=0%% (repeatable)")
    ap.add_argument("--keep-position", action="store_true",
                    help="slice the STL where it is (plate mm, origin front-left)")
    ap.add_argument("--place", metavar="X,Y", help="put the footprint's center at plate mm X,Y (origin front-left)")
    ap.add_argument("--allow-center", action="store_true", help="allow a footprint on the worn plate center")
    ap.add_argument("--one-object", action="store_true",
                    help="allow an STL of several separate pieces (sliced as one part that can't be skipped)")
    ap.add_argument("--cold", default="auto", choices=("auto", "on", "off"),
                    help="cold-room mode: enclosure soak and less cooling (auto: room below cold_room_c)")
    a = ap.parse_args()
    if len(a.files) < 2:
        ap.error("give at least one STL and the output file")
    stls, a.out = a.files[:-1], a.files[-1]
    meshes = [placement.load_tris(f) for f in stls]
    for f, tris in zip(stls, meshes):
        n = len(placement.pieces(tris))
        if n > 1 and not a.one_object:
            sys.exit("not sliced: %s holds %d separate pieces; give each part its own STL so a failed part can be "
                     "skipped (--one-object to slice it as one part)" % (f, n))
    suffix = "" if a.nozzle == "0.4" else " %s nozzle" % a.nozzle
    machine = "Bambu Lab P2S %s nozzle" % a.nozzle
    quality = a.quality or ("0.20mm Standard @BBL P2S" + suffix)
    filament = a.filament or ("Generic PLA @BBL P2S" + suffix)
    prof = flatten(machine, quality, filament)
    with open(os.path.join(prof, quality + ".json")) as f:
        proc = json.load(f)
    proc.update(curr_bed_type="Textured PEI Plate", enable_support="0")
    if a.supports != "off":
        proc.update(enable_support="1", support_type="tree(auto)",
                    support_on_build_plate_only="1" if a.supports == "plate" else "0")
        if a.supports == "slim":
            proc.update(support_style="tree_slim")
    for kv in a.set:
        k, _, v = kv.partition("=")
        if k not in proc:
            sys.exit("unknown process setting: %s" % k)
        proc[k] = v
    if a.brim == "outer":
        proc.update(brim_type="outer_only", brim_width="5")
    elif a.brim == "none":
        proc.update(brim_type="no_brim")
    with open(os.path.join(prof, filament + ".json")) as f:
        fil = json.load(f)
    with open(os.path.join(prof, machine + ".json")) as f:
        mach = json.load(f)
    cold, why = cold_mode(a.cold)
    print(why)
    if cold:
        print(make_cold(fil, mach))
    radius = siteconf.get("centre_keepout_mm") or 0
    state = siteconf.path("state_dir")
    with tempfile.TemporaryDirectory() as tmp:
        pj, out = os.path.join(tmp, "process.json"), os.path.join(tmp, "out.gcode.3mf")
        fj, mj = os.path.join(tmp, filament + ".json"), os.path.join(tmp, machine + ".json")
        for path, data in ((fj, fil), (mj, mach)):
            with open(path, "w") as f:
                json.dump(data, f)
        models, arrange, next_spot = [os.path.abspath(f) for f in stls], "1", None
        if a.keep_position:
            arrange = "0"
        else:
            block = np.concatenate(meshes)
            if a.place:
                x, _, y = a.place.partition(",")
                spot = (float(x), float(y))
            else:
                spot, next_spot = placement.pick_spot(block, radius, placement.next_start(state))
            if spot:
                x0, y0, x1, y1 = placement.bbox(block)
                dx, dy = spot[0] - (x0 + x1) / 2, spot[1] - (y0 + y1) / 2
                if not placement.on_plate([x0 + dx, y0 + dy, x1 + dx, y1 + dy]):
                    sys.exit("parts run off the plate at %g,%g" % spot)
                models, arrange = [], "0"
                for i, (f, tris) in enumerate(zip(stls, meshes)):
                    d = os.path.join(tmp, "p%d" % i)   # own folder: the file name is the part's name
                    os.mkdir(d)
                    models.append(os.path.join(d, os.path.basename(f)))
                    placement.write_stl(models[-1], placement.shift(tris, dx, dy))
            elif len(stls) > 1:
                sys.exit("parts too big as a block to keep off the plate center; lay them out and use --keep-position")
            else:
                print("too big to keep off the plate center; the slicer arranges it")
        with open(pj, "w") as f:
            json.dump(proc, f)
        r = subprocess.run([siteconf.path("appimage"), "--slice", "0", "--arrange", arrange, "--orient", "0",
                            "--load-settings", "%s;%s" % (mj, pj),
                            "--load-filaments", fj,
                            "--export-3mf", out] + models,
                           capture_output=True, text=True, timeout=600, cwd=tmp)
        warns, err = slicecheck.read_result(os.path.join(tmp, "result.json"))
        if err or not os.path.isfile(out):
            sys.exit("slice failed: %s %s" % (err or "", (r.stderr or r.stdout).strip()[-300:]))
        with open(os.path.join(tmp, "result.json")) as f:
            plate = json.load(f)["sliced_plates"][0]
        grams = sum(x.get("total_used_g", 0) for x in plate.get("filaments", []))
        print("%.1f g, %d min, supports %s" % (grams, round(plate.get("total_predication", 0) / 60), a.supports))
        for w in warns:
            print("SLICER WARNING:", w)
        if warns and not a.allow_warnings:
            sys.exit("not written: fix the warning (supports/orientation) or pass --allow-warnings")
        b = placement.sliced_bbox(out)
        if b:
            print("on the plate: x %.0f-%.0f, y %.0f-%.0f mm (brim included; origin front-left)" % (b[0], b[2], b[1], b[3]))
        found = parts.read_parts(out) or []
        if len(stls) > 1:
            if len(found) != len(stls):
                sys.exit("not written: %d parts but %d skippable objects in the slice" % (len(stls), len(found)))
            print("skippable parts:", ", ".join(p["name"] for p in found))
        objs = placement.sliced_objects(out) if len(stls) > 1 else [b]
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
