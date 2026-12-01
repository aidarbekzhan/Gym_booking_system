"""Shared temporary SQLite test fixture for Gym Booking System backend tests."""

import os
import sys
import tempfile
import unittest
from datetime import timedelta

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import api._database as db


class BaseBackendTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_path = db.DB_PATH
        self.orig_backup_dir = db.BACKUP_DIR
        self.orig_use_sqlite = db.USE_SQLITE
        db.DB_PATH = os.path.join(self.tmpdir.name, "test_gym.db")
        db.BACKUP_DIR = os.path.join(self.tmpdir.name, "backups")
        os.makedirs(db.BACKUP_DIR, exist_ok=True)
        db.USE_SQLITE = True
        db.init_db(force_reseed=True)

    def tearDown(self):
        db.DB_PATH = self.orig_db_path
        db.BACKUP_DIR = self.orig_backup_dir
        db.USE_SQLITE = self.orig_use_sqlite
        self.tmpdir.cleanup()

    def register_member(self, name, email):
        res = db.register_user(name, email, "+7 701 000 0000", "secret123")
        self.assertTrue(res["success"], res)
        return res["user"]["id"]

    def create_upcoming_session(self, code, capacity=5, time_str="10:00", days_ahead=2, category="Strength"):
        date_str = (db._now() + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
        res = db.add_session(code, f"Class {code}", "Coach", date_str, time_str, capacity, category)
        self.assertTrue(res["success"], res)
        return next(s for s in db.get_all_sessions() if s["session_code"] == code)
