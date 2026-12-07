"""Settings tab: a few site settings edited from the LAN page, saved into config.toml (comments and tables kept)."""
import ipaddress
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

# key, label, type, min, max, help
FIELDS = [
    ("phone_alerts", "Phone alerts", bool, None, None, "ntfy pushes for errors, stalls and finished jobs"),
    ("stall_minutes", "Stall alert after", int, 5, 240, "minutes without a new layer"),
    ("delete_timelapse", "Delete timelapse videos", bool, None, None, "empty the USB stick's /timelapse at each new job"),
    ("stick_max_age_days", "Delete print files after", int, 1, 365, "days on the USB stick (running job kept)"),
    ("centre_keepout_mm", "Plate centre keep-out", int, 0, 120, "mm radius refused when the print fits beside it; 0 = off"),
]
_lock = threading.Lock()


def validate(updates):
    """{key: raw value} -> {key: typed value}; ValueError on unknown keys or bad values."""
    spec = {f[0]: f for f in FIELDS}
    out = {}
    for k, v in updates.items():
        if k not in spec:
            raise ValueError("unknown setting: %s" % k)
        _, label, typ, lo, hi, _ = spec[k]
        if typ is bool:
            if not isinstance(v, bool):
                raise ValueError("%s: expected on/off" % label)
        else:
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError("%s: expected a whole number" % label)
            if not lo <= v <= hi:
                raise ValueError("%s: %d to %d" % (label, lo, hi))
        out[k] = v
    return out


def _toml(v):
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    return ("true" if v else "false") if isinstance(v, bool) else str(v)


def apply_text(text, updates):
    """Set top-level keys in TOML text: replace an existing line, else add before the first [table]."""
    lines = text.splitlines()
    table = next((i for i, l in enumerate(lines) if re.match(r"\s*\[", l)), len(lines))
    new = []
    for k, v in updates.items():
        line = "%s = %s" % (k, _toml(v))
        hit = next((i for i in range(table) if re.match(r"\s*%s\s*=" % re.escape(k), lines[i])), None)
        if hit is None:
            new.append(line)
        else:
            lines[hit] = line
    if new:
        at = table
        while table < len(lines) and at > 0 and lines[at - 1].lstrip().startswith("#"):   # keep a table's comment with it
            at -= 1
        if at < len(lines):
            new.append("")
        lines[at:at] = new
    return "\n".join(lines) + "\n"


def save(path, updates):
    """Write updates into the config file atomically; refuses a result that does not parse."""
    path = os.path.expanduser(path)
    with _lock:
        text = Path(path).read_text() if os.path.isfile(path) else ""
        out = apply_text(text, updates)
        if tomllib:
            tomllib.loads(out)
        mode = os.stat(path).st_mode & 0o777 if os.path.isfile(path) else 0o600
        write_private(path, out, 0o600 if "access_code" in updates else mode)


def write_private(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        file.write(text)
        os.fchmod(file.fileno(), mode)
    os.replace(file.name, path)


MAIL_FIELDS = ("smtp_host", "smtp_port", "from_address", "to_address", "smtp_user")


def read_mail(path):
    try:
        with open(path, "rb") as file:
            return tomllib.load(file).get("mail", {})
    except FileNotFoundError:
        return {}


def save_mail(path, values):
    with _lock:
        mail = read_mail(path)
        for key in MAIL_FIELDS:
            if key in values:
                mail[key] = values[key]
        if values.get("smtp_password"):
            mail["smtp_password"] = values["smtp_password"]
        if not mail.get("smtp_user"):
            mail.pop("smtp_user", None)
        write_private(path, "[mail]\n" + "".join(f"{key} = {_toml(value)}\n" for key, value in mail.items()))


def setup_values(section, values):
    keys = {
        "printer": ("printer_ip", "printer_serial", "access_code"),
        "phone": ("topic", "phone_alerts"),
        "email": (*MAIL_FIELDS, "smtp_password", "email_alerts"),
        "camera": ("webcam_url",),
    }
    if section not in keys or not isinstance(values, dict) or set(values) - set(keys[section]):
        raise ValueError("Invalid settings section.")
    cleaned = {}
    for key, value in values.items():
        if key in ("phone_alerts", "email_alerts"):
            if type(value) is not bool:
                raise ValueError("Select whether alerts are enabled.")
        elif key == "smtp_port":
            try:
                value = int(value)
            except (ValueError, TypeError):
                raise ValueError("Enter a valid SMTP port.") from None
            if not 1 <= value <= 65535:
                raise ValueError("Enter a valid SMTP port.")
        elif not isinstance(value, str) or len(value) > 512 or any(ord(c) < 32 for c in value):
            raise ValueError("Use a single line for each setting.")
        elif key != "smtp_password":
            value = value.strip()
        cleaned[key] = value
    if section == "printer":
        try:
            ipaddress.IPv4Address(cleaned.get("printer_ip", ""))
        except ValueError:
            raise ValueError("Enter the printer's IPv4 address.") from None
        serial = cleaned.get("printer_serial", "")
        if serial and not re.fullmatch(r"[A-Za-z0-9]+", serial):
            raise ValueError("Enter the printer serial using letters and numbers.")
        if not cleaned.get("access_code"):
            cleaned.pop("access_code", None)
    if section == "phone" and cleaned.get("topic") and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", cleaned["topic"]):
        raise ValueError("Use up to 64 letters, numbers, underscores or hyphens in the ntfy topic.")
    if section == "email" and cleaned.get("email_alerts"):
        if not all(cleaned.get(key) for key in MAIL_FIELDS[:-1]):
            raise ValueError("Enter the SMTP host, port, sender and recipient.")
        for key in ("from_address", "to_address"):
            if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+", cleaned[key]):
                raise ValueError("Enter one email address per field.")
    if section == "camera" and cleaned.get("webcam_url"):
        url = urlsplit(cleaned["webcam_url"])
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError("Enter an HTTP or HTTPS MJPEG URL without credentials.")
        if url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError("Enter a valid camera port.")
    return cleaned
