"""Tests for PET-1: multi-monitor work-area clamping and topmost Z-order maintenance."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import support  # noqa: E402

support.require_windows()  # pet.py needs tkinter and ctypes.windll
import pet


def test_clamp_keeps_cat_above_taskbar_with_bottom_margin():
    area = (0, 0, 1920, 1040)
    w, h = 96, 83
    # Dropped below taskbar -> clamped to bottom - h - MARGIN_BOTTOM
    cx, cy = pet.clamp_to_work_area(500, 1020, w, h, area)
    assert cx == 500
    assert cy == 1040 - h - pet.MARGIN_BOTTOM


def test_clamp_snaps_within_20px_of_taskbar_top():
    area = (0, 0, 1920, 1040)
    w, h = 96, 83
    max_y = 1040 - h - pet.MARGIN_BOTTOM
    # 15px above max_y -> snaps down to max_y
    _, cy_snap = pet.clamp_to_work_area(300, max_y - 15, w, h, area)
    assert cy_snap == max_y
    # 30px above max_y -> stays where placed
    _, cy_free = pet.clamp_to_work_area(300, max_y - 30, w, h, area)
    assert cy_free == max_y - 30


def test_clamp_works_on_secondary_monitor_with_negative_coordinates():
    # Secondary monitor placed to the left of primary
    area = (-1920, 0, 0, 1040)
    w, h = 96, 83
    cx, cy = pet.clamp_to_work_area(-2100, -50, w, h, area)
    assert cx == -1920
    assert cy == 0
    cx2, cy2 = pet.clamp_to_work_area(50, 1200, w, h, area)
    assert cx2 == -w
    assert cy2 == 1040 - h - pet.MARGIN_BOTTOM


def test_work_area_returns_valid_rect():
    l, t, r, b = pet.work_area()
    assert r > l
    assert b > t


if __name__ == "__main__":
    test_clamp_keeps_cat_above_taskbar_with_bottom_margin()
    test_clamp_snaps_within_20px_of_taskbar_top()
    test_clamp_works_on_secondary_monitor_with_negative_coordinates()
    test_work_area_returns_valid_rect()
    print("test_pet_workarea ok")
