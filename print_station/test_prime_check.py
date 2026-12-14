import io
import json
import os
import tempfile
import unittest

from PIL import Image, ImageDraw

from prime_check import PrimeCheck


def jpeg(line=False):
    im = Image.new('RGB', (320, 180), (120, 120, 120))
    if line:                                   # a dark line inside the default region
        ImageDraw.Draw(im).rectangle((250, 130, 256, 152), fill=(20, 20, 20))
    b = io.BytesIO()
    im.save(b, 'JPEG')
    return b.getvalue()


class PrimeCheckTests(unittest.TestCase):
    def run_job(self, frames, mode='observe'):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        shots = iter(frames)

        def grab():
            f = next(shots)
            if isinstance(f, Exception):
                raise f
            return f
        fails = []
        pc = PrimeCheck(d.name, grab, mode=mode, on_fail=fails.append, sleep=lambda s: None,
                        spawn=lambda f: f())
        pc.observe({'gcode_state': 'IDLE'})
        pc.observe({'gcode_state': 'PREPARE', 'subtask_name': 'part', 'stg_cur': 2})
        pc.observe({'stg_cur': 51})
        pc.observe({'gcode_state': 'RUNNING', 'stg_cur': 0})
        pc.observe({'gcode_state': 'FINISH', 'stg_cur': 255})
        job_dir = os.path.join(d.name, os.listdir(d.name)[0])
        with open(os.path.join(job_dir, 'job.json')) as f:
            return json.load(f), sorted(os.listdir(job_dir)), fails

    def test_line_seen(self):
        job, files, fails = self.run_job([jpeg(), jpeg(True), jpeg(True), jpeg(True)])
        self.assertEqual(job['result'], 'ok')
        self.assertEqual([s[1] for s in job['stages']], [2, 51, 0, 255])
        self.assertIn('before.jpg', files)
        self.assertEqual(fails, [])

    def test_no_line_observe_only(self):
        job, _, fails = self.run_job([jpeg()] * 4)
        self.assertEqual(job['result'], 'no line?')
        self.assertEqual(fails, [])

    def test_no_line_pauses_in_pause_mode(self):
        job, _, fails = self.run_job([jpeg()] * 4, mode='pause')
        self.assertEqual(len(fails), 1)

    def test_camera_down_never_fails_the_print(self):
        job, _, fails = self.run_job([TimeoutError()] * 4, mode='pause')
        self.assertEqual(job['result'], 'no frames')
        self.assertEqual(fails, [])


if __name__ == '__main__':
    unittest.main()
