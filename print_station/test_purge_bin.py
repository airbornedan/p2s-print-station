import json
import os
import tempfile
import unittest

from purge_bin import PurgeBin

TYPES = {'ams': {'tray_now': '255', 'ams': [{'id': '0', 'tray': [
    {'id': '0', 'tray_type': 'PLA'}, {'id': '1', 'tray_type': 'PLA'},
    {'id': '2', 'tray_type': 'PETG'}, {'id': '3', 'tray_type': 'PETG'}]}]}}


class PurgeBinTests(unittest.TestCase):
    def make(self, **kw):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent = []
        self.path = os.path.join(self.dir.name, 'purge_bin.json')
        b = PurgeBin(self.path, lambda m, p, a=(): self.sent.append((m, p)), **kw)
        b.observe(dict(TYPES, gcode_state='IDLE'))                         # first report: adopted
        return b

    def job(self, b, trays):
        b.observe({'gcode_state': 'PREPARE'})
        b.observe({'gcode_state': 'RUNNING', 'ams': {'tray_now': trays[0]}})
        for t in trays[1:]:
            b.observe({'ams': {'tray_now': '255'}})                        # unloading between trays
            b.observe({'ams': {'tray_now': t}})
        b.observe({'gcode_state': 'FINISH', 'ams': {'tray_now': '255'}})

    def counts(self, b):
        s = b.status()
        return s['starts'], s['changes'], s['type_changes'], s['blobs']

    def test_one_blob_per_start_and_change(self):
        b = self.make()
        self.job(b, ['0'])
        self.job(b, ['0', '1', '0'])
        self.assertEqual(self.counts(b), (2, 2, 0, 4))

    def test_material_type_change_adds_a_blob(self):
        b = self.make()
        self.job(b, ['0'])              # PLA
        self.job(b, ['2'])              # start in PETG after PLA: 2
        self.job(b, ['3', '0'])         # PETG start (1), change to PLA (2)
        self.assertEqual(self.counts(b), (3, 1, 2, 6))

    def test_unknown_type_counts_one(self):
        b = self.make()
        self.job(b, ['0'])
        self.job(b, ['9'])              # tray type never reported
        self.assertEqual(self.counts(b), (2, 0, 0, 2))

    def test_restart_adopts_running_job_and_persists(self):
        b = self.make()
        self.job(b, ['0'])
        b2 = PurgeBin(self.path, lambda *a: None)
        b2.observe(dict(TYPES, gcode_state='RUNNING'))
        b2.observe({'ams': {'tray_now': '0'}})                             # mid-job restart: no new start
        b2.observe({'ams': {'tray_now': '1'}})
        self.assertEqual(self.counts(b2), (1, 1, 0, 2))

    def test_old_gram_file_starts_fresh(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        path = os.path.join(self.dir.name, 'purge_bin.json')
        with open(path, 'w') as f:
            json.dump({'grams': 11.0, 'starts': 11, 'learned_g': 0}, f)
        s = PurgeBin(path, lambda *a: None).status()
        self.assertEqual((s['blobs'], s['starts'], s['capacity_blobs']), (0, 0, 200))

    def test_check_point_alerts_each_start_until_learned(self):
        b = self.make(capacity_blobs=3)
        for _ in range(5):
            self.job(b, ['0'])
        msgs = [m for m, _ in self.sent]
        self.assertEqual(sum('Check how full' in m for m in msgs), 3)      # starts 3, 4, 5
        self.assertIn('5 blobs', b.emptied(full=True))
        s = b.status()
        self.assertEqual((s['blobs'], s['capacity_blobs'], s['learned']), (0, 5, True))

    def test_learned_capacity_warns_once_then_full(self):
        b = self.make(capacity_blobs=3)
        for _ in range(10):
            self.job(b, ['0'])
        b.emptied(full=True)            # capacity 10
        self.sent.clear()
        for _ in range(11):
            self.job(b, ['0'])
        msgs = [m for m, _ in self.sent]
        self.assertEqual(sum('about 80%' in m for m in msgs), 1)
        self.assertEqual(sum('probably full' in m for m in msgs), 2)       # starts 10 and 11

    def test_grams_readout(self):
        b = self.make(blob_g=0.29)
        for _ in range(7):
            self.job(b, ['0'])
        self.assertEqual(b.status()['grams'], 2.0)


if __name__ == '__main__':
    unittest.main()
