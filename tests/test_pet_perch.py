"""Tests for PET-3: perch mini-pedestal timer text and hover quick actions."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import support  # noqa: E402

support.require_windows()  # pet.py needs tkinter and ctypes.windll
import pet  # noqa: E402


class TestPetPerchAndQuickBar(unittest.TestCase):
    def test_perch_timer_text_idle_is_empty(self):
        self.assertEqual(pet.perch_timer_text({}), "")
        self.assertEqual(pet.perch_timer_text({"mode": "idle", "remaining": 1500}), "")

    def test_perch_timer_text_focus_and_break(self):
        self.assertEqual(pet.perch_timer_text({"mode": "focus", "remaining": 125}), "集中 02:05")
        self.assertEqual(pet.perch_timer_text({"mode": "focus", "remaining": 60, "paused": True}), "集中 01:00 ⏸")
        self.assertEqual(pet.perch_timer_text({"mode": "break", "remaining": 300}), "休憩 05:00")

    def test_quick_actions_for_states(self):
        idle_acts = [a for _, a in pet.quick_actions_for({"mode": "idle"})]
        self.assertEqual(idle_acts, ["start", "chat", "bgm"])
        run_acts = [a for _, a in pet.quick_actions_for({"mode": "focus", "paused": False})]
        self.assertEqual(run_acts, ["toggle", "reset", "chat", "bgm"])
        pause_labels = dict(pet.quick_actions_for({"mode": "focus", "paused": True}))
        self.assertIn("▶", pause_labels)


if __name__ == "__main__":
    unittest.main()
