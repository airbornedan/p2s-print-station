# P2S print station

LAN web page for a Bambu Lab P2S: watch, pause, stop, skip parts, cameras. No Bambu Studio GUI or Handy.

![Print Station monitor showing a completed print, the printer camera, temperature readings, controls, and AMS filament levels](docs/print-station-monitor.png)

Slicing and starting prints are command-line tools in `tools/bambu`: `slice.py` (stops on slicer warnings), `upload.py`, `start.py`.

Optional: remote monitoring through your web server, a phone app (status, AMS, camera), public JSON status.

**Caveats:** unofficial; firmware updates may break it. Flask's dev server: keep it on the LAN or behind the remote layer. Print control needs the printer in LAN + Developer mode.

## Needs

- Linux, Python 3.11+, ffmpeg
- Bambu Studio AppImage (optional, for `tools/bambu/slice.py`)
- USB stick in the printer's screen port

## Install

```
git clone https://github.com/airbornedan/p2s-print-station ~/print-station
python3 -m venv ~/.local/share/print_station/venv
~/.local/share/print_station/venv/bin/pip install -r ~/print-station/requirements.txt
mkdir -p ~/.config/print_station
cp ~/print-station/config.example.toml ~/.config/print_station/config.toml   # then edit
```

For command-line slicing, extract the P2S profiles from the AppImage (not shipped; AGPL):

```
cd ~/.local/share/print_station/bbl && <AppImage> --appimage-extract 'resources/profiles/BBL*'
```

Run: `cd ~/print-station/print_station && ~/.local/share/print_station/venv/bin/python station.py`, open `http://<host>:8078/`.
Command-line tools (status, slice, start, control): [tools/bambu](tools/bambu/README.md).
As a service: `deploy/print-station.service` → `~/.config/systemd/user/`, then `systemctl --user enable --now print-station`.

Open **Set up printer** on the monitor for first-time configuration. Enter the printer's LAN IP, serial, and access code, then save and test the connection. The serial and code can also come from Bambu Studio's saved config. Environment overrides (`P2S_IP`, `P2S_SERIAL`, and `P2S_ACCESS_CODE`) take precedence. The access code changes on a cloud ↔ LAN switch.

After setup, use **Settings** to configure optional phone alerts or a second camera. Each section has setup help and a test or preview. The Settings page is available on the station's LAN listener.

## Phone alerts (ntfy)

Every print, however it was started, alerts through [ntfy.sh](https://ntfy.sh): start, pause or run-out, printer error, no new layer for at least `stall_minutes` (20), finish. Set `alert_on_start = false` to skip the start alert if you start every job yourself. Install ntfy on your phone, subscribe to a long random topic on ntfy.sh, and enter that same topic under **Settings → Phone alerts**. Save and send a test notification. You can also put the topic directly in `~/.config/ntfy/topic` (`ntfy_topic_file`).

To send alerts through your own notification service instead, set `notify_url` in `config.toml`: each alert is POSTed there as JSON (`title`, `text`, `priority`, `sender`, `actions`), and goes to ntfy.sh if that fails. `actions` are buttons (`label`, `kind: post`, `url`) the service may offer; ntfy.sh ignores them.

## Prime-line check

Before each print the printer draws a load line at the plate's front edge (stage 51, "Printing calibration lines"). The station takes a camera frame as that stage starts and three after it ends, and scores the change in the line's region of the picture (`prime_check_roi`, fractions of the frame; pixels that changed, per thousand). Frames, scores and the job's stage timeline go to `<state_dir>/prime_check/<job>/`. `prime_check = "observe"` (default) only records; `"pause"` also pauses the print and alerts when the score is under `prime_check_threshold`. Set the region and threshold from a few recorded jobs, including a clear or pale filament, before using `pause`.

## Filament inventory

The **Filament** tab (LAN only) lists every spool, loaded or on the shelf, with the grams left. Add spools there (brand, material, color, grams, count). A loaded spool is recognized by its AMS tag; reused Bambu tags work as IDs as long as the tag's material matches the spool (the printer loads and purges at the tag's temperatures). When a slot is loaded with an untagged spool or an unknown tag, the station sends a notice asking which spool it is, with a button per likely spool; the tab offers the same choice. Each print's grams per filament are read from its print file and subtracted at the end (the percent done for a failed or stopped print). The printer's remain % is ignored. `start.py` warns when a loaded spool has fewer grams than the print needs. `GET /api/filament/summary?material=PETG` returns one sentence for a voice assistant; `POST /api/filament/spools` takes `brand`, `material`, `color`, `grams`, `count` and an optional `tag` (a tag ID read by an NFC reader).

## Purge bin

The station counts purge blobs in the bin under the chute: one per print start and per tray change during a print, two when the material type changes (PLA to PETG, including a start after a print in another type). At `purge_bin_capacity_blobs` (200) it asks you at each print start to check the bin. When it is full, tap **Emptied, it was full** (or `POST /api/purge-bin/emptied` with `{"full": true}`): the count becomes the capacity, with alerts at 80% and at every start once full. **Emptied** just resets the count. `GET /api/purge-bin` shows blobs, and grams at `purge_blob_g` (0.29 g) each.

## Remote monitoring (optional)

Timed, password-protected `https://<server>/printer/` via reverse SSH tunnel. Remote can monitor, pause, resume, stop and skip parts.

Server (Apache):
1. `a2enmod proxy proxy_http headers`; add `IncludeOptional /etc/apache2/printer-remote/*.conf` to the HTTPS vhost.
2. `remote/printer-remote-ctl` → `/usr/local/sbin/`; cron: `* * * * * root /usr/local/sbin/printer-remote-ctl expire`.
3. `htpasswd -c /etc/apache2/.htpasswd-printer <user>`.
4. Key-only `tunnel` account, limited to `PermitListen 127.0.0.1:8079`. Station host's key for `remote_admin`.

Station host: install `remote/print-remote-tunnel.service` as a user unit; link `remote/printer_remote.py` as `printer-remote`.

```
printer-remote on 2      # open 2 hours
printer-remote allow <ip|any>
printer-remote off
```

**JSON status:** while remote is on, the station pushes a sanitized snapshot every 5 min. Server: key-only `printer-status` account with forced command `python3 json_status/receive.py` (plus `schema.py`), writable `/var/lib/printer-status`; serve `json_status/status.php`.

**Phone app:** see `print_station/mobile/README.md`.

## Plate sides

Optional. Paint 1–6 dots (silver with a red center) along each plate side's left edge (looking in, the camera side), in a row along the back ~60% of that edge, 10–60 mm apart, with no other red objects in that area; `tools/bambu/plateside.py --read` counts them with the chamber camera. `start.py` refuses sides listed in `no_print_sides` and records each first layer in a per-side wear map (`platemap.py`) that `slice.py` uses to place parts on the least-used spot. `worn_spots` seeds wear from before tracking. Faded red centers can misread; pass `start.py --side N` to name the side.

## Tests

From `print_station/`:

```
python -m unittest test_link_policy test_gcodecheck test_slicecheck test_settings test_stick_cleanup test_plate_centre test_printer_stage test_alert_route test_purge_bin test_prime_check test_filament mobile.test_mobile mobile.test_push
(cd json_status && python -m unittest discover -p 'test_*.py')
```

## License

MIT
