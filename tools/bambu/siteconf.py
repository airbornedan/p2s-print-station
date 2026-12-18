"""Site settings. Order: environment variable, then $PRINT_STATION_CONFIG
(default ~/.config/print_station/config.toml), then the placeholders below.
See config.example.toml."""
import os

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

# key: (default, environment variable or None)
DEFAULTS = {
    "printer_ip": ("192.0.2.10", "P2S_IP"),
    "printer_serial": ("", "P2S_SERIAL"),
    "access_code": ("", "P2S_ACCESS_CODE"),
    "bambu_studio_conf": ("~/.config/BambuStudio/BambuStudio.conf", None),
    "port": (8078, "PRINT_STATION_PORT"),
    "remote_port": (8079, "PRINT_STATION_REMOTE_PORT"),
    "inbox": ("~/print_inbox", "PRINT_INBOX"),
    "work_dir": ("~/.local/share/print_station/work", None),
    "state_dir": ("~/.local/state/print_station", None),
    "venv_python": ("~/.local/share/print_station/venv/bin/python", None),
    "appimage": ("~/applications/Bambu_Studio.AppImage", "PRINT_STATION_APPIMAGE"),
    "profiles_dir": ("~/.local/share/print_station/bbl/squashfs-root/resources/profiles/BBL", None),
    "webcam_url": ("http://192.0.2.20:8081", "PRINT_STATION_WEBCAM"),
    "camera_width": (1280, "PRINT_STATION_CAM_W"),
    "vibration_every": (12, None),
    "centre_keepout_mm": (30, None),
    "no_print_sides": ({}, None),       # {"side": "reason"}: start.py refuses these plate sides
    "worn_spots": ([], None),           # [{side, center [x, y] mm, radius_mm, uses}]: wear before the plate map began
    "cold_room_c": (18, None),          # slice.py cold-room mode below this room temperature (C)
    "ntfy_topic_file": ("~/.config/ntfy/topic", None),   # phone alerts (ntfy.sh topic); missing file = off
    "notify_url": ("", None),           # optional: POST alerts as JSON to your own service first; ntfy.sh is the fallback
    "stall_minutes": (20, None),
    "alert_on_start": (True, None),     # phone alert when a job starts (off if you only start jobs yourself)
    "purge_start_g": (1.0, None),       # purge-bin estimate: grams per print start (load + purge), per tray change
    "purge_change_g": (0.6, None),
    "purge_bin_capacity_g": (0, None),  # 0 = learn it: "Emptied, it was full" records the count as the capacity
    "prime_check": ("observe", None),   # off / observe (save frames + score) / pause (pause when no line is seen)
    "prime_check_roi": ([0.74, 0.70, 0.84, 0.87], None),   # line's region in the camera picture (fractions x0 y0 x1 y1)
    "prime_check_threshold": (5.0, None),  # changed pixels per thousand in the region; below = no line
    "delete_timelapse": (True, None),   # empty the USB stick's /timelapse at each new job
    "stick_max_age_days": (5, None),    # delete print files older than this from the USB stick
    "phone_alerts": (True, None),       # ntfy pushes on/off (the topic file must exist too)
    "remote_admin": ("root@203.0.113.10", None),
    "tunnel_target": ("tunnel@example.com", None),
    "tunnel_key": ("~/.ssh/id_tunnel", None),
    "status_target": ("printer-status@203.0.113.10", None),
    "status_key": ("~/.ssh/printer_status", None),
    "mobile_enabled": (False, "PRINT_MOBILE_ENABLED"),
    "mobile_origin": ("https://print.example.com", "PRINT_MOBILE_ORIGIN"),
    "filament_overrides": ({}, None),   # {filament profile: {slicer key: value}}, applied on every slice
}

_file = None


def config_file():
    return os.path.expanduser(os.environ.get("PRINT_STATION_CONFIG", "~/.config/print_station/config.toml"))


def reload():
    """Re-read the config file on the next get() (after the Settings tab saves it)."""
    global _file
    _file = None


def _load():
    global _file
    if _file is None:
        path = config_file()
        _file = {}
        if tomllib and os.path.isfile(path):
            with open(path, "rb") as f:
                _file = tomllib.load(f)
    return _file


def get(key):
    default, env = DEFAULTS[key]
    raw = os.environ.get(env) if env else None
    value = raw if raw not in (None, "") else _load().get(key, default)
    if isinstance(default, bool) and isinstance(value, str):
        value = value.strip().lower() in ("1", "true", "yes", "on")
    elif isinstance(default, int) and not isinstance(default, bool):
        value = int(value)
    return value


def path(key):
    """A setting that names a file or directory, with ~ expanded."""
    return os.path.expanduser(str(get(key)))
