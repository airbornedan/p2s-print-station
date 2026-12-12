"""Shared on-demand camera readers with expiring viewer leases and bounded I/O."""
import os
import secrets
import selectors
import subprocess
import threading
import time
import urllib.request
import uuid


def split_jpegs(buf):
    frames = []
    while True:
        a = buf.find(b'\xff\xd8')
        b = buf.find(b'\xff\xd9', a + 2) if a >= 0 else -1
        if b < 0:
            # Bound corrupt input; a valid single JPEG here is well below 8 MiB.
            return frames, buf[-8 * 1024 * 1024:]
        frames.append(buf[a:b + 2])
        buf = buf[b + 2:]


def part(jpg):
    return b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(jpg)).encode() + b'\r\n\r\n' + jpg + b'\r\n'


class FFmpegReader:
    def __init__(self, command, log=None):
        self.proc = subprocess.Popen(command, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE if log else subprocess.DEVNULL, bufsize=0)
        if log:
            threading.Thread(target=log, args=(self.proc.stderr,), daemon=True).start()
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.proc.stdout, selectors.EVENT_READ)

    def read(self):
        if not self.selector.select(0.5):
            return None
        data = os.read(self.proc.stdout.fileno(), 65536)
        if not data:
            raise OSError('Camera connection ended')
        return data

    def close(self):
        self.selector.close()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()


class MjpegReader:
    def __init__(self, url):
        if not url:
            raise ValueError("Second camera is not configured")
        self.response = urllib.request.urlopen(url, timeout=5)

    def read(self):
        data = self.response.read1(65536)
        if not data:
            raise OSError("Camera connection ended")
        return data

    def close(self):
        self.response.close()


class WebcamReader:
    skip_frames = 10   # the first frames after the camera opens are often corrupt

    def __init__(self, url):
        self.url, self.session = url, uuid.uuid4().hex
        self.stop = threading.Event()
        self.response = urllib.request.urlopen(f'{url}/stream?session={self.session}', timeout=2)
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    def _heartbeat(self):
        while not self.stop.wait(5):
            try:
                urllib.request.urlopen(f'{self.url}/heartbeat?session={self.session}', timeout=2).close()
            except Exception:
                pass

    def read(self):
        data = self.response.read1(65536)
        if not data:
            raise OSError('Webcam connection ended')
        return data

    def close(self):
        self.stop.set()
        self.response.close()
        self.thread.join(timeout=3)
        try:
            urllib.request.urlopen(f'{self.url}/stop?session={self.session}', timeout=2).close()
        except Exception:
            pass


class CameraHub:
    """One reader per camera, shared by every viewer.

    The printer camera copes badly with many connections (each failed or dropped one lingers on the
    printer), so a camera connects at most once per COOLDOWN seconds, whoever asks, and never
    reconnects by itself: after a failure or a drop it stays stopped until a viewer asks again.
    It stays connected LINGER seconds after the last viewer leaves, so reloads reuse it."""
    TTL = 20
    MAX_VIEW = 600      # a viewer's stream ends after 10 minutes; Reconnect rejoins the open stream
    FIRST_FRAME = 60    # seconds to wait for the first frame (the printer camera can take nearly a minute)
    STALL = 15          # seconds without a frame, once streaming, before giving up
    COOLDOWN = 60       # seconds between connect attempts to one camera
    LINGER = 120        # seconds a reader stays connected after its last viewer leaves

    def __init__(self, factories, clock=time.monotonic):
        self.factories, self.clock = factories, clock
        self.cond = threading.Condition(threading.RLock())
        self.leases = {}
        self.sources = {name: dict(frame=None, at=None, seq=0, running=False, error=None,
                                   attempt=None, linger_until=None)
                        for name in factories}

    def _prune(self):
        now = self.clock()
        for key in list(self.leases):
            lease = self.leases[key]
            if lease['until'] <= now or now - lease['started'] >= self.MAX_VIEW:
                del self.leases[key]

    def acquire(self, owner, source):
        with self.cond:
            self._prune()
            if source not in self.sources:
                raise ValueError('Unknown camera')
            if len(self.leases) >= 12 or sum(v['owner'] == owner for v in self.leases.values()) >= 2:
                raise ValueError('Too many camera viewers')
            key = secrets.token_urlsafe(24)
            now = self.clock()
            self.leases[key] = dict(owner=owner, source=source, until=now + self.TTL, started=now)
            self._ensure(source)
            return key

    def _retry_in(self, state):
        if state['attempt'] is None:
            return 0
        return max(0, self.COOLDOWN - (self.clock() - state['attempt']))

    def _ensure(self, source):
        """Start the reader unless it is running or the camera was tried less than COOLDOWN ago."""
        state = self.sources[source]
        if state['running'] or self._retry_in(state) > 0:
            return
        state.update(running=True, error=None, attempt=self.clock(), linger_until=None)
        threading.Thread(target=self._run, args=(source,), daemon=True).start()

    def renew(self, key, owner):
        with self.cond:
            self._prune()
            lease = self.leases.get(key)
            if not lease or lease['owner'] != owner:
                return False
            lease['until'] = self.clock() + self.TTL
            return True

    def release(self, key, owner):
        with self.cond:
            if self.leases.get(key, {}).get('owner') == owner:
                del self.leases[key]
                self.cond.notify_all()

    def release_owner(self, owner):
        with self.cond:
            for key in list(self.leases):
                if self.leases[key]['owner'] == owner:
                    del self.leases[key]
            self.cond.notify_all()

    def _wanted(self, source):
        with self.cond:
            self._prune()
            state = self.sources[source]
            if any(v['source'] == source for v in self.leases.values()):
                state['linger_until'] = None
                return True
            if state['linger_until'] is None:
                state['linger_until'] = self.clock() + self.LINGER
            return self.clock() < state['linger_until']

    def health(self, source):
        with self.cond:
            s = self.sources[source]
            age = None if s['at'] is None else max(0, self.clock() - s['at'])
            return dict(running=s['running'], frame_age_seconds=age, retry_in=round(self._retry_in(s)),
                        state='live' if s['running'] and age is not None and age < 5 else
                        'connecting' if s['running'] else
                        'stopped' if s['error'] else 'off')

    def _run(self, source):
        state = self.sources[source]
        reader = None
        try:
            reader = self.factories[source]()
            buf = b''
            skip = getattr(reader, 'skip_frames', 0)
            last = self.clock()
            limit = self.FIRST_FRAME
            while self._wanted(source):
                chunk = reader.read()
                if chunk:
                    frames, buf = split_jpegs(buf + chunk)
                    if skip:
                        dropped = min(skip, len(frames))
                        frames, skip = frames[dropped:], skip - dropped
                        if dropped:
                            last = self.clock()
                    if frames:
                        last = self.clock()
                        limit = self.STALL
                        with self.cond:
                            state.update(frame=frames[-1], at=last, seq=state['seq'] + 1, error=None)
                            self.cond.notify_all()
                if self.clock() - last > limit:
                    raise TimeoutError('No fresh camera frames')
        except Exception as exc:
            with self.cond:
                state['error'] = type(exc).__name__
        finally:
            if reader:
                try:
                    reader.close()
                except Exception:
                    pass
            with self.cond:
                state.update(running=False, frame=None, at=None, linger_until=None)
                self.cond.notify_all()

    def snapshot(self, path, timeout=12):
        """Notification snapshots share the live reader; require a post-request frame."""
        path.write_bytes(self.frame(timeout))

    def frame(self, timeout=12):
        """One printer frame taken after this call, from the shared reader (never a second connection).
        Waits out a connect cooldown within timeout."""
        owner = "snapshot-" + secrets.token_hex(8)
        started = self.clock()
        deadline = started + timeout
        state = self.sources['bambu']
        fresh = lambda: state['frame'] is not None and state['at'] >= started  # noqa: E731
        while True:
            key = self.acquire(owner, 'bambu')   # starts the reader unless it runs or is cooling down
            try:
                with self.cond:
                    # Wait for a frame, or for the reader to stop (failed, or never started: cooldown).
                    left = deadline - self.clock()
                    if state['running']:
                        self.cond.wait_for(lambda: fresh() or not state['running'], timeout=max(0, left))
                    if fresh():
                        return state['frame']
                    pause = min(deadline - self.clock(), self._retry_in(state) + 0.5)
            finally:
                self.release(key, owner)
            if pause <= 0 and self.clock() >= deadline:
                raise TimeoutError('No fresh printer image')
            time.sleep(max(0, pause))

    def frames(self, key, owner, fps=1, valid=lambda: True, auto_renew=False):
        seen = -1
        with self.cond:
            lease = self.leases.get(key)
            if not lease or lease['owner'] != owner or lease.get('streaming'):
                return
            lease['streaming'] = True
        try:
            while valid():
                with self.cond:
                    self._prune()
                    lease = self.leases.get(key)
                    if not lease or lease['owner'] != owner:
                        return
                    if auto_renew:
                        lease['until'] = self.clock() + self.TTL
                    s = self.sources[lease['source']]
                    self.cond.wait_for(lambda: s['seq'] != seen or key not in self.leases, timeout=3)
                    if key not in self.leases or not s['running']:
                        return
                    fresh = s['frame'] is not None and self.clock() - s['at'] < 5 and s['seq'] != seen
                    seen = s['seq']
                    frame = s['frame'] if fresh else None
                # Whitespace makes broken downstream connections detectable even during upstream stalls.
                yield part(frame) if frame else b'\r\n'
                time.sleep(1 / fps)
        finally:
            self.release(key, owner)
