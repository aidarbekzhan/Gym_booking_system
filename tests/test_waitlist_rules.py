"""Unit tests for smart waitlist queuing and automatic promotion."""

import unittest

from tests._base import BaseBackendTestCase, db


class WaitlistRulesTests(BaseBackendTestCase):
    def test_join_requires_full_session_and_prevents_duplicates(self):
        filler = self.register_member("Filler User", "filler@gym.kz")
        uid = self.register_member("Waitlist User", "wl@gym.kz")
        open_session = self.create_upcoming_session("SES-301", capacity=3)
        res = db.join_waitlist(open_session["id"], uid)
        self.assertFalse(res["success"])
        self.assertIn("still has free spots", res["error"])

        full = self.create_upcoming_session("SES-305", capacity=1)
        self.assertTrue(db.create_booking(full["id"], filler)["success"])
        self.assertTrue(db.join_waitlist(full["id"], uid)["success"])
        dup = db.join_waitlist(full["id"], uid)
        self.assertFalse(dup["success"])
        self.assertIn("already on the waitlist", dup["error"])

        self.assertTrue(db.leave_waitlist(full["id"], uid)["success"])

    def test_auto_promotion_skips_member_at_limit(self):
        a_id = self.register_member("Member A", "a@gym.kz")
        b_id = self.register_member("Member B", "b@gym.kz")
        c_id = self.register_member("Member C", "c@gym.kz")

        one_spot = self.create_upcoming_session("SES-302", capacity=1)
        s_extra1 = self.create_upcoming_session("SES-303", capacity=5)
        s_extra2 = self.create_upcoming_session("SES-304", capacity=5)

        book_a = db.create_booking(one_spot["id"], a_id)
        self.assertTrue(book_a["success"])

        self.assertTrue(db.create_booking(s_extra1["id"], b_id)["success"])
        self.assertTrue(db.create_booking(s_extra2["id"], b_id)["success"])

        self.assertTrue(db.join_waitlist(one_spot["id"], b_id)["success"])
        self.assertTrue(db.join_waitlist(one_spot["id"], c_id)["success"])

        cancel_a = db.cancel_booking(book_a["booking_code"], a_id)
        self.assertTrue(cancel_a["success"])
        self.assertTrue(cancel_a["promoted"])

        c_bookings = db.get_user_bookings(c_id)
        self.assertEqual(len(c_bookings), 1)
        self.assertEqual(c_bookings[0]["source"], "WAITLIST")
        self.assertEqual(len(db.get_user_waitlist(b_id)), 1)


if __name__ == "__main__":
    unittest.main()
