# tools/bambu

Command-line P2S tools. Settings: `siteconf.py`. Shared connection: `p2s.py`.

Run with the station's venv (see [Install](../../README.md#install)): `~/.local/share/print_station/venv/bin/python status.py`. System Python lacks `paho-mqtt`.

## Access code and modes

The LAN access code is a credential; never commit it. Read from `$P2S_ACCESS_CODE`, `config.toml`, or Bambu Studio's saved config. It changes on cloud ↔ LAN switch.

| | Cloud | LAN + Developer |
|---|---|---|
| Status, AMS, file list, USB upload | yes | yes |
| Start, stop, pause, light | no ("verify failed") | yes |
| Camera (port 322) | no | yes |
| Bambu Handy | yes | no |

## Slicing

1. Flatten profiles once (the CLI needs complete settings):
   ```
   python3 profiles.py squashfs-root/resources/profiles/BBL out \
       "Bambu Lab P2S 0.4 nozzle" "0.12mm High Quality @BBL P2S" "Bambu PLA Matte @BBL P2S"
   ```
2. Slice:
   ```
   <AppImage> --slice 0 --arrange 0 --orient 0 \
     --load-settings "out/Bambu Lab P2S 0.4 nozzle.json;out/0.12mm High Quality @BBL P2S.json" \
     --load-filaments "out/Bambu PLA Matte @BBL P2S.json" \
     --export-3mf part.gcode.3mf part.stl
   ```

- `--arrange 0` keeps the mesh's XY: 1:1 plate mm, origin front-left, must fit 0–256 mm. `--arrange 1` recentres.
- Merge a part and its print aids (e.g. break-off fins) into one STL first.
- Weight and time: `Metadata/slice_info.config` in the 3MF.
- The AppImage can't render thumbnails headless; `thumb.py part.gcode.3mf [#RRGGBB]` adds them.
- Flattened `brim_type` is null; set `outer_only` for a brim.

## Plate center

The plate's center wears first: after repeated prints there, parts can come loose. `slice.py` places each part in a quadrant beside the center, the next quadrant each time (`~/.local/state/print_station/slice_spot`), and refuses a slice whose footprint, brim included, touches the 30 mm circle (`centre_keepout_mm`) when the part could fit beside it. `--place X,Y` picks the spot (plate mm, origin front-left); `--allow-center` overrides. Several STLs move together as one block, keeping their layout; `--keep-position` leaves them where they are. The print station's web page applies the same circle.

**Plate wear map.** `start.py --local` adds each started print's first layer (parts, brims, supports, prime tower; not the purge line) to its plate side, on a 2 mm grid; PETG counts 2 uses, other filaments 1 (`platemap.py`, store `~/.local/state/print_station/platemap.db`). Side 5's worn center is seeded at 100 uses. `slice.py` then puts the part where the cells under it have the least use on `--side N` (default: the side of the last recorded print); the quadrant rotation breaks ties. The station's Plates tab shows each side's map. `platemap.py show | add <file> <side> | reset <side> | png <side> <out>`; `reset` after replacing a plate.

**Multi-part plates must be skippable.** Give `slice.py` one STL per part: each becomes its own labelled object, so a part that fails mid-print can be skipped (printer panel or the station). `slice.py` refuses an STL holding several separate pieces (`--one-object` overrides) and a multi-part slice without one skippable object per part. The center check covers each part.

## Multi-color

`slice.py ground.stl@1 tracks.stl@2 ties.stl@3 out.gcode.3mf --supports off` makes one object with one part per STL, each on its filament, as Bambu Studio's "load as a single object with multiple parts": parts keep their layout and heights. A part without `@N` uses filament 1. `--filament`, repeated, sets filament 1, 2, ... (missing ones repeat the last). A prime tower goes in a free plate corner. The object can be skipped only as a whole, and an STL may hold several pieces (e.g. all the ties). Then `start.py out.gcode.3mf 2,0,3 --local out.gcode.3mf` loads filament 1 from AMS slot 2, filament 2 from slot 0, filament 3 from slot 3.

## Scripts

- `render.py part.gcode.3mf out.png "#68724D"`: preview image.
- `upload.py part.gcode.3mf`: copy to the USB stick.
- `start.py <name.gcode.3mf> <ams_slot 0-3 | slot,slot,...> [url] [--local file] [--vibration] [--side N] [--any-side] [--any-nozzle]`: with `--local`, refuses a file sliced for a different nozzle size than the printer is set to. Start a file on the stick; a comma list gives each filament's slot (multi-color); vibration calibration only with `--vibration`. Plate side: `--side N`, else it homes, lowers the bed 30 mm and counts the dots (about 75 s); refuses sides 2 and 5 unless `--any-side`, and a side it can't read.
- `platemap.py show | add | reset | png`: plate wear map, see "Plate wear map".
- `plateside.py [frame.jpg | --read]`: plate side on the bed (red-centered dots on the front-left edge, counted from a camera frame); `--read` first moves the bed to the reading height.
- `status.py`, `hms.py`: state, temperatures, AMS, errors.
- `control.py {stop|pause|resume|light_on|light_off|silent|standard|sport|ludicrous}`: speed names set the print speed level.
- `cam.py {snap out.jpg | clip <secs> out.mp4}`: `snap` takes a frame from the running station (`/api/camera-frame`), direct only when the station is down; `clip` connects directly.
- `clear_and_check.py`: stop and clear an error.
- `gcode.py <file.gcode> [--yes]`: send G-code lines (e.g. Bambu's purge-chute offset files); idle printer only; shows the lines without `--yes`; logs to `~/.local/share/print_station/gcode_sent.log`.
- Purge-chute offset: +0.5 (X55.6; stock X55.1), checked good 29 November 2026. The calibration file labeled "+1.5" is really +2.5 (X57.6).
- `gcodecheck.py part.gcode.3mf`: checks the start G-code has the AMS load, bed leveling and nozzle heat (an incomplete machine profile drops them). The station and `start.py --local` refuse a file that fails.
- `estimate.py parts.toml`: sliced filament estimates and a print-requirements table for a project (format in the docstring). Stops on a slicer warning unless the job has `allow_warnings = true`.
- `slice.py part.stl[@N] [part2.stl[@N] ...] out.gcode.3mf --supports off|tree|plate [--set key=value ...]`: slices with the station's profiles; `--supports` is required; `--set` overrides a process or filament setting (e.g. `wall_loops=6`, `textured_plate_temp=60`); config.toml `[filament_overrides."<profile>"]` applies to every slice with that filament, `--set` wins. Never `sparse_infill_density=0%`: the slicer then drops solid top and bottom layers too, leaving open ends; use 10% or more. Writes nothing on a slicer warning (e.g. "floating cantilever") unless `--allow-warnings`. Placement: see "Plate center"; `--keep-position` slices the STL where it is (plate mm).
- Cold room (`slice.py --cold auto|on|off`, default auto): below `cold_room_c` (18 C), read from the idle bed (`ambient.py`; unknown while the bed is warm), the print holds the bed at temperature for a 10 min enclosure soak before starting and cools less (PETG: part fan 15-40%, off for 5 layers, bed +8 C; PLA: auxiliary fan off, part fan off for 2 layers).
- `slicecheck.py part.gcode.3mf`: the slicer's warnings for an already-sliced file (re-slices its model).

## Printer quirks

- The camera takes one RTSP connection: a second one drops the first. Anything that reads the camera goes through the station's shared reader, or it cuts off every station viewer (who then waits out the 60 s reconnect cooldown).

- Files on the stick are `ftp:///<name>`. `file:///sdcard/<name>` or a missing file fails with `print_error 83902466` and state FAILED.
- FAILED persists after `clean_print_error` or `stop`; starting a new job clears it.
