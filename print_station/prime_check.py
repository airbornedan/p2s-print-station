"""Prime-line check: did filament come out when the printer drew its load line at the plate's front edge?

The printer reports stage 51 ("Printing calibration lines") while it draws the line. Frames are taken when
stage 51 starts and after it ends, saved with the job's stage timeline, and the change inside the line's
region of the picture (`roi`, fractions of width/height) is scored (pixels that changed, per thousand). Modes: 'off', 'observe' (record and
score only), 'pause' (also pause the print and alert when the score is under `threshold`).
Fed the raw incremental MQTT reports, like JobAlerts.
"""
import io
import json
import os
import threading
import time

LINE = 51
ACTIVE = ('RUNNING', 'PAUSE', 'PREPARE', 'SLICING')
AFTER_S = (3, 10, 25)            # frames this long after stage 51 ends (toolhead moves clear)


def score(before, after, roi):
    """Pixels in the region that changed clearly (by more than 30 of 255), per thousand. Needs Pillow."""
    from PIL import Image, ImageChops, ImageFilter
    a = Image.open(io.BytesIO(before)).convert('L')
    b = Image.open(io.BytesIO(after)).convert('L').resize(a.size)
    w, h = a.size
    box = (int(roi[0] * w), int(roi[1] * h), int(roi[2] * w), int(roi[3] * h))
    d = ImageChops.difference(a.crop(box).filter(ImageFilter.GaussianBlur(1)),
                              b.crop(box).filter(ImageFilter.GaussianBlur(1)))
    hist = d.histogram()
    return round(1000 * sum(hist[31:]) / (sum(hist) or 1), 1)


class PrimeCheck:
    def __init__(self, root, grab, mode='observe', roi=(0.74, 0.70, 0.84, 0.87), threshold=5.0,
                 on_fail=None, clock=time.time, sleep=time.sleep, spawn=None):
        self.root, self.grab, self.mode, self.roi, self.threshold = root, grab, mode, roi, threshold
        self.on_fail, self.clock, self.sleep = on_fail, clock, sleep
        self.before = None                # JPEG taken as the line starts
        self.spawn = spawn or (lambda f: threading.Thread(target=f, daemon=True).start())
        self.lock = threading.Lock()
        self.state = self.stage = None
        self.job = None                   # dict for the job being watched

    def _dir(self):
        return os.path.join(self.root, self.job['id'])

    def _save(self, name, data):
        os.makedirs(self._dir(), exist_ok=True)
        with open(os.path.join(self._dir(), name), 'wb' if isinstance(data, bytes) else 'w') as f:
            f.write(data if isinstance(data, bytes) else json.dumps(data, indent=1))

    def _shot(self, name):
        try:
            jpg = self.grab()
        except Exception as e:                # camera busy or off: note it, never break the print
            self.job['notes'].append('%s: no frame (%s)' % (name, type(e).__name__))
            return None
        self._save(name + '.jpg', jpg)
        return jpg

    def observe(self, p):
        if self.mode == 'off':
            return
        todo = []
        with self.lock:
            state = p.get('gcode_state', self.state)
            stage = p.get('stg_cur', self.stage)
            was_state, was_stage = self.state, self.stage
            self.state, self.stage = state, stage
            if was_state is None:
                return                         # first report after a restart: no job of ours
            if state in ACTIVE and was_state not in ACTIVE:                # a new job
                t = self.clock()
                self.before = None
                self.job = dict(id=time.strftime('%Y%m%d-%H%M%S', time.localtime(t)) + '_' +
                                str(p.get('subtask_name') or 'job')[:40].replace('/', '_'),
                                name=p.get('subtask_name'), started=t, stages=[], notes=[], done=False)
            if self.job is None or self.job.get('done'):
                return
            if 'subtask_name' in p:
                self.job['name'] = p['subtask_name']
            if stage != was_stage:
                self.job['stages'].append([round(self.clock() - self.job['started'], 1), stage])
                if stage == LINE:
                    todo.append(self._before)
                elif was_stage == LINE:
                    todo.append(self._after)
            if state not in ACTIVE and was_state in ACTIVE:
                self.job['done'] = True
                self._save('job.json', self.job)
        for f in todo:                                       # outside the lock: these take it themselves
            self.spawn(f)

    def _before(self):
        with self.lock:
            if self.job and not self.job['done']:
                self.before = self._shot('before')

    def _after(self):
        start = self.clock()
        frames = []
        for wait in AFTER_S:
            self.sleep(max(0, start + wait - self.clock()))
            with self.lock:
                if not self.job:
                    return
                frames.append(self._shot('after_%02ds' % wait))
        with self.lock:
            job = self.job
            before = self.before
            scores = [score(before, f, self.roi) if before and f else None for f in frames]
            job['scores'] = dict(zip(['after_%02ds' % w for w in AFTER_S], scores))
            best = max([s for s in scores if s is not None], default=None)
            job['result'] = 'no frames' if best is None else ('ok' if best >= self.threshold else 'no line?')
            self._save('job.json', job)
            failed = job['result'] == 'no line?'
        if failed and self.mode == 'pause' and self.on_fail:
            self.on_fail(job)
