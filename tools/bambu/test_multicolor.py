import os
import tempfile
import unittest
import zipfile

import placement
import slice as slicer
import start


class PartFilaments(unittest.TestCase):
    def test_marked_and_bare_parts(self):
        stls, slots = slicer.part_filaments(["ground.stl@1", "tracks.STL@3", "ties.stl", "a@b.stl"])
        self.assertEqual(stls, ["ground.stl", "tracks.STL", "ties.stl", "a@b.stl"])
        self.assertEqual(slots, [1, 3, None, None])

    def test_filament_zero_is_refused(self):
        with self.assertRaises(SystemExit):
            slicer.part_filaments(["ground.stl@0"])

    def test_assemble_list_is_one_object_kept_in_place(self):
        plate = slicer.assemble_list(["/t/a.stl", "/t/b.stl"], [1, 2], "x.gcode.3mf")["plates"][0]
        self.assertFalse(plate["need_arrange"])
        objs = plate["objects"]
        self.assertEqual([o["filaments"] for o in objs], [[1], [2]])
        # 0 means "don't merge" to the slicer; one shared index above 0 makes them one object.
        self.assertEqual({tuple(o["assemble_index"]) for o in objs}, {(1,)})


class TowerSpot(unittest.TestCase):
    def test_tower_clears_the_print_and_the_center(self):
        for b in ([20, 20, 120, 120], [140, 140, 240, 240], [20, 150, 100, 240]):
            x, y = placement.tower_spot(b, 30)
            t = [x - 5, y - 5, x - 5 + placement.TOWER[0], y - 5 + placement.TOWER[1]]
            apart = t[2] <= b[0] or b[2] <= t[0] or t[3] <= b[1] or b[3] <= t[1]
            self.assertTrue(apart, (b, t))
            self.assertTrue(placement.on_plate(t))
            self.assertFalse(placement._touches(t, 30))

    def test_no_corner_free(self):
        self.assertIsNone(placement.tower_spot([0, 0, 256, 256], 30))


class StartMapping(unittest.TestCase):
    def sliced(self, used, maps=5):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "x.gcode.3mf")
        info = '<metadata key="filament_maps" value="%s"/>' % " ".join(["1"] * maps)
        info += "".join('<filament id="%d"/>' % i for i in used)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("Metadata/slice_info.config", info)
        return path

    def test_one_slot_serves_every_used_filament(self):
        self.assertEqual(start.mapping(self.sliced([2]), [3]), [-1, 3, -1, -1, -1])

    def test_slot_per_filament(self):
        self.assertEqual(start.mapping(self.sliced([1, 2, 3], 3), start.parse_slots("2,0,3")), [2, 0, 3])

    def test_missing_slot_is_refused(self):
        with self.assertRaises(ValueError):
            start.mapping(self.sliced([1, 2, 3], 3), [2, 0])

    def test_bad_slot(self):
        with self.assertRaises(ValueError):
            start.parse_slots("1,4")


if __name__ == "__main__":
    unittest.main()
