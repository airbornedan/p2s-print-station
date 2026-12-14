import os
import tempfile
import unittest

from purge_bin import PurgeBin


class PurgeBinTests(unittest.TestCase):
    def make(self, **kw):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent = []
        path = os.path.join(self.dir.name, 'purge_bin.json')
        b = PurgeBin(path, lambda m, p, a=(): self.sent.append((m, p)), start_g=1.0, change_g=0.5, **kw)
        b.observe({'gcode_state': 'IDLE', 'ams': {'tray_now': '255'}})      # first report: adopted
        return b, path

    def job(self, b, trays):
        b.observe({'gcode_state': 'PREPARE'})
        b.observe({'gcode_state': 'RUNNING', 'ams': {'tray_now': trays[0]}})
        for t in trays[1:]:
            b.observe({'ams': {'tray_now': '255'}})                        # unloading between trays
            b.observe({'ams': {'tray_now': t}})
        b.observe({'gcode_state': 'FINISH', 'ams': {'tray_now': '255'}})

    def test_counts_starts_and_changes(self):
        b, _ = self.make()
        self.job(b, ['0'])
        self.job(b, ['1', '2', '1'])
        s = b.status()
        self.assertEqual((s['starts'], s['changes'], s['grams']), (2, 2, 3.0))

    def test_restart_adopts_running_job_and_persists(self):
        b, path = self.make()
        self.job(b, ['0'])
        b2 = PurgeBin(path, lambda *a: None, start_g=1.0, change_g=0.5)
        b2.observe({'gcode_state': 'RUNNING', 'ams': {'tray_now': '0'}})   # mid-job restart: no new start
        b2.observe({'ams': {'tray_now': '3'}})
        s = b2.status()
        self.assertEqual((s['starts'], s['changes'], s['grams']), (1, 1, 1.5))

    def test_warn_once_then_full_at_each_start(self):
        b, _ = self.make(capacity_g=5)
        for _ in range(6):
            self.job(b, ['0'])
        msgs = [m for m, _ in self.sent]
        self.assertEqual(sum('about' in m for m in msgs), 1)               # 4th start: 80%, once
        self.assertEqual(sum('probably full' in m for m in msgs), 2)       # 5th and 6th starts

    def test_learns_capacity_when_emptied_full(self):
        b, _ = self.make()
        for _ in range(10):
            self.job(b, ['0'])
        self.assertIn('10 prints', self.sent[-1][0])                       # uncalibrated reminder
        self.assertIn('10 g', b.emptied(full=True))
        s = b.status()
        self.assertEqual((s['grams'], s['capacity_g']), (0.0, 10.0))
        for _ in range(8):
            self.job(b, ['0'])
        self.assertIn('about 80%', self.sent[-1][0])


if __name__ == '__main__':
    unittest.main()
