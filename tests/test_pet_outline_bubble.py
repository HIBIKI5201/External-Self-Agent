"""Tests for PET-2: 1px lavender rim outline and dark-glass speech bubble."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import support  # noqa: E402

support.require_windows()  # pet.py needs tkinter and ctypes.windll
import pet  # noqa: E402


class TestPetOutlineAndBubble(unittest.TestCase):
    def test_theme_constants(self):
        self.assertEqual(pet.RIM_COLOR, "#8b7cf6")
        self.assertEqual(pet.BUBBLE_BG, "#1c1c26")
        self.assertGreater(pet.BUBBLE_ALPHA, 0.8)
        self.assertLessEqual(pet.BUBBLE_ALPHA, 1.0)

    def test_compute_outline_single_pixel(self):
        outline = pet.compute_outline_pixels({(2, 2)}, 5, 5)
        self.assertEqual(outline, {(1, 2), (3, 2), (2, 1), (2, 3)})

    def test_compute_outline_clamps_to_bounds(self):
        outline = pet.compute_outline_pixels({(0, 0)}, 3, 3)
        self.assertEqual(outline, {(1, 0), (0, 1)})

    def test_compute_outline_empty_mask(self):
        self.assertEqual(pet.compute_outline_pixels(set(), 4, 4), set())

    def test_compute_outline_never_overwrites_opaque(self):
        opaque = {(1, 1), (2, 1), (1, 2), (2, 2)}
        outline = pet.compute_outline_pixels(opaque, 4, 4)
        self.assertTrue(outline.isdisjoint(opaque))
        self.assertEqual(len(outline), 8)


if __name__ == "__main__":
    unittest.main()
