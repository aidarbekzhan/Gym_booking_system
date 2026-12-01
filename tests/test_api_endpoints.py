"""Integration tests for Flask API routes and role access control (BR-07)."""

import unittest

from tests._base import BaseBackendTestCase, db
from api.index import app


class ApiEndpointsTests(BaseBackendTestCase):
    def setUp(self):
        super().setUp()
        self.client = app.test_client()

    def _register_and_token(self, email="api@gym.kz"):
        resp = self.client.post("/api/auth/register", json={
            "full_name": "API Member",
            "email": email,
            "phone": "+7 701 111 2233",
            "password": "password123",
        })
        self.assertEqual(resp.status_code, 201)
        return resp.get_json()["data"]["token"]

    def test_register_book_cancel_flow_and_admin_forbidden_for_member(self):
        token = self._register_and_token()
        headers = {"Authorization": f"Bearer {token}"}

        sessions_resp = self.client.get("/api/sessions")
        self.assertEqual(sessions_resp.status_code, 200)
        self.assertGreater(len(sessions_resp.get_json()["data"]), 0)

        upcoming = self.create_upcoming_session("SES-501", capacity=4)
        book_resp = self.client.post("/api/book", json={"session_id": upcoming["id"]}, headers=headers)
        self.assertEqual(book_resp.status_code, 200)
        code = book_resp.get_json()["data"]["booking_code"]

        cancel_resp = self.client.post("/api/cancel", json={"booking_code": code}, headers=headers)
        self.assertEqual(cancel_resp.status_code, 200)

        # BR-07: regular member gets 403 on admin endpoints
        admin_resp = self.client.post("/api/backup", headers=headers)
        self.assertEqual(admin_resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
