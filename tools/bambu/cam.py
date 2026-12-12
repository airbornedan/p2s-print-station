"""Grab from the P2S chamber camera. LAN + Developer mode only (port 322 is closed in cloud mode).

The P2S exposes RTSP-over-TLS on port 322, like the X1 (not the P1/A1 port-6000 binary stream):
    rtsps://bblp:<access_code>@<ip>:322/streaming/live/1   (H.264, 1920x1080, 30 fps)

    P2S_ACCESS_CODE=<lan code> python3 cam.py snap out.jpg      # one still
    P2S_ACCESS_CODE=<lan code> python3 cam.py clip 10 out.mp4    # N-second H.264 clip (stream copy)

The camera takes one connection: a second one drops the first, so a direct grab cuts off everyone watching
the station. snap therefore asks the running station for a frame from its shared reader (scaled back up to
1920 wide; plateside.py is tuned to that) and connects directly only when the station is not running.
clip always connects directly and drops station viewers.
"""
import io, os, subprocess, sys, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(__file__))
import p2s
import siteconf

NATIVE_W = 1920

def url():
    return "rtsps://bblp:%s@%s:%d/streaming/live/1" % (p2s.code(), p2s.IP, p2s.CAM_PORT)

def station_frame():
    """JPEG bytes from the station's shared reader, or None if the station is not running."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/camera-frame" % siteconf.get("port"), timeout=170) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise SystemExit("station camera: %s" % e.read().decode("utf-8", "replace")[:200])
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return None
        raise SystemExit("station camera: %s" % e.reason)


def snap(out):
    data = station_frame()
    if data is not None:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        if img.width < NATIVE_W:
            img = img.resize((NATIVE_W, round(img.height * NATIVE_W / img.width)), Image.LANCZOS)
        img.save(out, quality=95)
        print("wrote", out)
        return
    # Station down: connect directly. -update 1 writes a single image; RTSP over TCP is reliable here.
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-rtsp_transport", "tcp",
                    "-i", url(), "-frames:v", "1", "-update", "1", out], check=True)
    print("wrote", out)

def clip(secs, out):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-rtsp_transport", "tcp",
                    "-i", url(), "-t", str(secs), "-c", "copy", out], check=True)
    print("wrote", out)

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "snap"
    if cmd == "snap":
        snap(sys.argv[2] if len(sys.argv) > 2 else "cam.jpg")
    elif cmd == "clip":
        clip(int(sys.argv[2]), sys.argv[3])
    else:
        raise SystemExit("usage: cam.py snap <out.jpg> | cam.py clip <secs> <out.mp4>")
