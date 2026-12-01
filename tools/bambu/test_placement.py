import unittest

import numpy as np

import placement


def box(w, h):
    """Two triangles covering a w x h footprint at the origin."""
    return np.array([[[0, 0, 0], [w, 0, 0], [w, h, 1]], [[0, 0, 0], [w, h, 1], [0, h, 0]]], dtype=float)


class PickSpot(unittest.TestCase):
    def test_small_part_goes_to_the_next_quadrant(self):
        (cx, cy), nxt = placement.pick_spot(box(40, 40), 30, start=1)
        self.assertEqual((cx, cy, nxt), (192, 64, 2))

    def test_placed_part_clears_the_center(self):
        for start in range(4):
            spot, _ = placement.pick_spot(box(90, 60), 30, start)
            b = placement.bbox(placement.move(box(90, 60), *spot))
            self.assertFalse(placement._touches(b, 30), (start, b))
            self.assertTrue(placement.on_plate(b))

    def test_long_part_slides_along_an_edge(self):
        spot, _ = placement.pick_spot(box(200, 40), 30, 0)
        b = placement.bbox(placement.move(box(200, 40), *spot))
        self.assertFalse(placement._touches(b, 30))

    def test_part_too_big_to_avoid_the_center(self):
        spot, nxt = placement.pick_spot(box(170, 170), 30, 3)
        self.assertEqual((spot, nxt), (None, 3))


def cube(x, y, s=10.0):
    """Closed cube, corner at x, y."""
    v = np.array([[x + a, y + b, c] for a in (0, s) for b in (0, s) for c in (0, s)])
    f = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
         (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    return v[np.array(f)]


class Pieces(unittest.TestCase):
    def test_one_cube_is_one_piece(self):
        self.assertEqual(len(placement.pieces(cube(0, 0))), 1)

    def test_two_apart_are_two_pieces(self):
        b = placement.pieces(np.concatenate([cube(0, 0), cube(50, 0)]))
        self.assertEqual(sorted(x[0] for x in b), [0, 50])

    def test_nested_shell_stays_one_piece(self):
        inner = cube(3, 3, 4)
        inner[:, :, 2] += 3
        self.assertEqual(len(placement.pieces(np.concatenate([cube(0, 0), inner]))), 1)

    def test_shift_keeps_layout_and_grounds(self):
        t = cube(0, 0)
        t[:, :, 2] += 7
        m = placement.shift(t, 5, -2)
        self.assertEqual(placement.bbox(m), [5, -2, 15, 8])
        self.assertEqual(m[:, :, 2].min(), 0)


if __name__ == "__main__":
    unittest.main()
