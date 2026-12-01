"""Unit tests for gamification: streak, XP, quiet hours multiplier, levels and badges."""

import unittest

from tests._base import BaseBackendTestCase, db


class GamificationTests(BaseBackendTestCase):
    def test_quiet_hours_double_xp_and_cancel_removes_flame_and_xp(self):
        self.assertEqual(db.xp_multiplier("14:00"), 2)
        self.assertEqual(db.xp_multiplier("19:00"), 1)

        uid = self.register_member("Gamify User", "xp@gym.kz")
        quiet_session = self.create_upcoming_session("SES-401", capacity=5, time_str="14:00")
        booked = db.create_booking(quiet_session["id"], uid)
        self.assertTrue(booked["success"])

        # 20 * 2 (quiet hours) + 50 (First Workout badge) = 90 XP
        progress = db.get_user_progress(uid)
        self.assertEqual(progress["xp"], 90)
        self.assertEqual(db.get_user_by_id(uid)["streak"], 1)

        cancelled = db.cancel_booking(booked["booking_code"], uid)
        self.assertTrue(cancelled["success"])
        self.assertEqual(db.get_user_by_id(uid)["streak"], 0)
        self.assertEqual(db.get_user_progress(uid)["xp"], 0)

    def test_checkin_awards_attendance_xp_and_updates_level(self):
        uid = self.register_member("Level User", "lvl@gym.kz")
        s1 = self.create_upcoming_session("SES-402", capacity=5, time_str="13:00")
        booked = db.create_booking(s1["id"], uid)
        self.assertTrue(booked["success"])

        checkin = db.checkin_booking(booked["booking_code"])
        self.assertTrue(checkin["success"], checkin)

        # Booking 40 + Check-in 60 (x2 quiet hours) + Badge 50 = 150 XP -> Regular
        progress = db.get_user_progress(uid)
        self.assertEqual(progress["xp"], 150)
        self.assertEqual(progress["level"]["key"], "regular")


if __name__ == "__main__":
    unittest.main()
