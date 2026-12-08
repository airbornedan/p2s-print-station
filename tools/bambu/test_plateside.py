"""plateside.count on a synthetic frame: N red-centered dots in a row at the front-left edge."""
import unittest

from PIL import Image, ImageDraw

import plateside


def frame(n, x0=270, y0=555):
    img = Image.new("RGB", (1920, 1080), (120, 118, 112))   # gray plate
    d = ImageDraw.Draw(img)
    for i in range(n):
        x, y = x0 + 55 * i, y0 + 18 * i
        d.ellipse([x - 14, y - 10, x + 14, y + 10], fill=(200, 200, 205))   # silver dot
        d.ellipse([x - 6, y - 4, x + 6, y + 4], fill=(170, 90, 110))        # red center
    return img


class Count(unittest.TestCase):
    def test_each_side(self):
        for n in range(1, 7):
            self.assertEqual(plateside.count(frame(n)), n)

    def test_none(self):
        self.assertEqual(plateside.count(frame(0)), 0)

    def test_red_print_ignored(self):
        img = frame(3)
        ImageDraw.Draw(img).rectangle([600, 300, 900, 500], fill=(200, 30, 30))   # a red part on the plate
        self.assertEqual(plateside.count(img), 3)


if __name__ == "__main__":
    unittest.main()
