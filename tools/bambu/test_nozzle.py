import os
import tempfile
import unittest
import zipfile

import start


def slice_file(d, meta):
    path = os.path.join(d, 'part.gcode.3mf')
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('Metadata/slice_info.config', '<config><plate>%s</plate></config>' % meta)
    return path


class NozzleCheck(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)

    def test_reads_sliced_nozzle(self):
        p = slice_file(self.d.name, '<metadata key="nozzle_diameters" value="0.6"/>')
        self.assertEqual(start.sliced_nozzle(p), 0.6)

    def test_falls_back_to_filament_entry(self):
        p = slice_file(self.d.name, '<filament id="1" type="PLA" nozzle_diameter="0.40"/>')
        self.assertEqual(start.sliced_nozzle(p), 0.4)

    def test_match_passes(self):
        self.assertIsNone(start.nozzle_problem(0.4, 0.4))

    def test_mismatch_refuses(self):
        msg = start.nozzle_problem(0.4, 0.6)
        self.assertIn('sliced for 0.4 mm, printer is set to 0.6 mm', msg)

    def test_unknown_refuses(self):
        self.assertIn('--any-nozzle', start.nozzle_problem(None, 0.4))
        self.assertIn('--any-nozzle', start.nozzle_problem(0.4, None))


if __name__ == '__main__':
    unittest.main()
