"""Unit tests for core booking & cancellation rules (FR-03, BR-04, BR-05, BR-08)."""

import unittest
from datetime import timedelta

from tests._base import BaseBackendTestCase, db


class BookingRulesTests(BaseBackendTestCase):
    def test_fr03_no_overbooking_on_full_session(self):
        uid = self.register_member("Member One", "m1@gym.kz")
        full = next(s for s in db.get_all_sessions() if s["session_code"] == "SES-106")
        res = db.create_booking(full["id"], uid)
        self.assertFalse(res["success"])
        self.assertIn("fully booked", res["error"])

    def test_br04_active_booking_limit_and_duplicate_prevention(self):
        uid = self.register_member("Member Two", "m2@gym.kz")
        s1 = self.create_upcoming_session("SES-201")
        s2 = self.create_upcoming_session("SES-202")
        s3 = self.create_upcoming_session("SES-203")

        self.assertTrue(db.create_booking(s1["id"], uid)["success"])
        dup = db.create_booking(s1["id"], uid)
        self.assertFalse(dup["success"])
        self.assertIn("already have a booking", dup["error"])

        self.assertTrue(db.create_booking(s2["id"], uid)["success"])
        third = db.create_booking(s3["id"], uid)
        self.assertFalse(third["success"])
        self.assertIn("Booking limit reached", third["error"])

    def test_br08_started_class_cannot_be_booked(self):
        uid = self.register_member("Member Late", "late@gym.kz")
        past_dt = db._now() - timedelta(minutes=15)
        db.add_session(
            "SES-204", "Started Class", "Coach",
            past_dt.strftime("%Y-%m-%d"), past_dt.strftime("%H:%M"), 5, "Boxing"
        )
        started = next(s for s in db.get_all_sessions() if s["session_code"] == "SES-204")
        res = db.create_booking(started["id"], uid)
        self.assertFalse(res["success"])
        self.assertIn("already started", res["error"])

    def test_br05_cancel_frees_seat_and_rejects_non_owner(self):
        owner = self.register_member("Owner", "owner@gym.kz")
        other = self.register_member("Other", "other@gym.kz")
        s1 = self.create_upcoming_session("SES-205", capacity=3)

        booked = db.create_booking(s1["id"], owner)
        self.assertTrue(booked["success"])
        self.assertEqual(db.get_session_by_id(s1["id"])["booked_count"], 1)

        denied = db.cancel_booking(booked["booking_code"], other)
        self.assertFalse(denied["success"])

        cancelled = db.cancel_booking(booked["booking_code"], owner)
        self.assertTrue(cancelled["success"], cancelled)
        self.assertEqual(db.get_session_by_id(s1["id"])["booked_count"], 0)

    def test_finished_classes_do_not_count_for_br04(self):
        uid = self.register_member("Member Finished", "fin@gym.kz")
        s1 = self.create_upcoming_session("SES-206")
        s2 = self.create_upcoming_session("SES-207")
        s3 = self.create_upcoming_session("SES-208")

        self.assertTrue(db.create_booking(s1["id"], uid)["success"])
        self.assertTrue(db.create_booking(s2["id"], uid)["success"])

        ended_dt = db._now() - timedelta(minutes=90)
        conn = db._sqlite_get_conn()
        conn.execute(
            "UPDATE sessions SET session_date = ?, session_time = ? WHERE id = ?",
            (ended_dt.strftime("%Y-%m-%d"), ended_dt.strftime("%H:%M"), s1["id"]),
        )
        conn.commit()
        conn.close()

        res = db.create_booking(s3["id"], uid)
        self.assertTrue(res["success"], res)


if __name__ == "__main__":
    unittest.main()
