import io, os, tempfile, unittest, zipfile

import numpy as np

import platemap


def sliced(gcode, ftype="PLA"):
    """A minimal .gcode.3mf in memory with this plate G-code and one filament of this type."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Metadata/plate_1.gcode", gcode)
        z.writestr("Metadata/slice_info.config", '<plate><filament id="1" type="%s" used_g="5"/></plate>' % ftype)
    buf.seek(0)
    return buf


START = "G90\nM83\nG1 X18 Y1 F3000\nG1 X100 Y1 E10 ; purge line\n; MACHINE_START_GCODE_END\n"
LAYER1 = "; CHANGE_LAYER\nG1 X10 Y10\nG1 X20 Y10 E1\nG1 X40 Y40\nG3 X44 Y40 I2 J0 E1\n"
LAYER2 = "; CHANGE_LAYER\nG1 X200 Y200\nG1 X220 Y200 E1\n"


def box(x0, y0, w, h):
    return np.array([[[x0, y0, 0], [x0 + w, y0, 0], [x0 + w, y0 + h, 0]],
                     [[x0, y0, 0], [x0 + w, y0 + h, 0], [x0, y0 + h, 0]],
                     [[x0, y0, 5], [x0 + w, y0, 5], [x0 + w, y0 + h, 5]]], dtype=float)


class Footprint(unittest.TestCase):
    def test_first_layer_only_no_purge_line(self):
        m = platemap.footprint(sliced(START + LAYER1 + LAYER2))
        self.assertTrue(m[5:10, 5].all())            # x 10-20 at y 10
        self.assertFalse(m[:, 0].any())              # purge line at y 1 is start G-code
        self.assertFalse(m[100, 100])                # layer 2 at 200,200
        self.assertFalse(m[21, 20])                  # travel to 40,40 doesn't extrude

    def test_arc_bulges_off_its_chord(self):
        m = platemap.footprint(sliced(START + LAYER1))
        self.assertTrue(m[21, 19])                   # G3 (ccw) 40,40 -> 44,40 about 42,40 passes below, 42,38
        self.assertFalse(m[21, 20])

    def test_petg_counts_double(self):
        self.assertEqual(platemap.weight(platemap.materials(sliced("", "PETG"))), 2)
        self.assertEqual(platemap.weight(platemap.materials(sliced("", "PLA"))), 1)


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = platemap.connect(os.path.join(self.dir.name, "m.db"))

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def test_side_5_center_seeded_worn(self):
        c = platemap.counts(self.db, 5)
        self.assertEqual(c[64, 64], 100)
        self.assertEqual(c[5, 5], 0)
        self.assertEqual(platemap.counts(self.db, 4).max(), 0)

    def test_prints_add_up_and_reset_clears(self):
        for ftype in ("PLA", "PETG"):
            platemap.record(sliced(START + LAYER1, ftype), 4, "x", db=self.db)
        self.assertEqual(platemap.counts(self.db, 4)[6, 5], 3)
        self.assertEqual(platemap.last_side(self.db), 4)
        platemap.reset(self.db, 4)
        self.assertEqual(platemap.counts(self.db, 4).max(), 0)

    def test_png_renders(self):
        self.assertTrue(platemap.png(self.db, 5).startswith(b"\x89PNG"))


class BestSpot(unittest.TestCase):
    def test_avoids_used_cells(self):
        use = np.zeros((platemap.N, platemap.N))
        use[:64, :] = 5                              # left half worn
        (cx, cy), wear = platemap.best_spot(box(0, 0, 40, 40), use, prefer=(64, 64))
        self.assertGreater(cx - 20, 128)             # whole part on the right half
        self.assertEqual(wear, 0)

    def test_empty_map_takes_the_preferred_spot(self):
        use = np.zeros((platemap.N, platemap.N))
        (cx, cy), _ = platemap.best_spot(box(0, 0, 40, 40), use, prefer=(192, 64))
        self.assertLess(abs(cx - 192) + abs(cy - 64), 4)

    def test_part_too_big(self):
        use = np.zeros((platemap.N, platemap.N))
        self.assertEqual(platemap.best_spot(box(0, 0, 300, 40), use), (None, None))


if __name__ == "__main__":
    unittest.main()
