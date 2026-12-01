import json
import os
import sqlite3
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

# The local suite always uses a temporary SQLite database, even if .env sets DATABASE_URL.
with patch.dict(os.environ, {"DATABASE_URL": ""}):
    from api import _database as db


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(TemporaryDirectory()))
        self.database_path = directory / "gym.db"
        self.backup_directory = directory / "backups"
        self.backup_directory.mkdir()
        self.now = stack.enter_context(patch.object(db, "_now", return_value=datetime(2026, 1, 10, 9)))
        stack.enter_context(patch.multiple(
            db,
            DB_PATH=str(self.database_path),
            JSON_DB_PATH=str(directory / "gym_store.json"),
            BACKUP_DIR=str(self.backup_directory),
            USE_SQLITE=True,
            _ADMIN_SYNCED=False,
            _MEMORY_FALLBACK=None,
        ))
        db.init_db()

    def create_session(self, code, *, date="2026-01-11", time="14:00", capacity=4):
        result = db.add_session(code, "Test workout", "Test trainer", date, time, capacity)
        self.assertTrue(result["success"], result)
        return next(row["id"] for row in db.get_all_sessions() if row["session_code"] == code)

    def create_member(self, name):
        result = db.register_user(f"Test {name}", f"{name.lower()}@example.test", "87010000000", "local-test-password")
        self.assertTrue(result["success"], result)
        return result["user"]["id"]

    def test_capacity_constraint_and_booking_foreign_key(self):
        session = self.create_session("SES-901", capacity=1)
        with closing(db._sqlite_get_conn()) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE sessions SET booked_count = 2 WHERE id = ?", (session,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""INSERT INTO bookings
                    (booking_code, session_id, member_name, member_phone, created_at)
                    VALUES ('BK-TEST', -1, 'Test member', '87010000000', '2026-01-10 09:00:00')""")
            self.assertEqual(conn.execute("SELECT booked_count FROM sessions WHERE id = ?", (session,)).fetchone()[0], 0)

    def test_booking_limit_and_cancellation_window(self):
        member = self.create_member("Member")
        sessions = [self.create_session(code) for code in ("SES-901", "SES-902", "SES-903")]
        bookings = [db.create_booking(session, member) for session in sessions[:2]]
        for booking in bookings:
            self.assertTrue(booking["success"], booking)
        blocked = db.create_booking(sessions[2], member)
        self.assertFalse(blocked["success"], blocked)

        self.now.return_value += timedelta(hours=24, seconds=1)
        expired = db.cancel_booking(bookings[0]["booking_code"], member)
        self.assertFalse(expired["success"], expired)
        self.assertIn("Cancellation window closed", expired["error"])

        self.now.return_value -= timedelta(seconds=1)
        cancelled = db.cancel_booking(bookings[0]["booking_code"], member)
        self.assertTrue(cancelled["success"], cancelled)
        replacement = db.create_booking(sessions[2], member)
        self.assertTrue(replacement["success"], replacement)

    def test_legacy_migration_retains_booking_and_allows_reusing_archived_code(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                PRAGMA foreign_keys = ON;
                CREATE TABLE sessions (
                    id INTEGER PRIMARY KEY, session_code TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL, trainer TEXT NOT NULL, session_date TEXT NOT NULL,
                    session_time TEXT NOT NULL, capacity INTEGER NOT NULL, booked_count INTEGER NOT NULL,
                    category TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE bookings (id INTEGER PRIMARY KEY, session_id INTEGER REFERENCES sessions(id));
                INSERT INTO sessions VALUES (
                    42, 'SES-906', 'Old workout', 'Test trainer', '2026-01-09', '14:00',
                    4, 1, 'Fitness', '2026-01-08 09:00:00'
                );
                INSERT INTO bookings VALUES (99, 42);
            """)

            db._sqlite_migrate_sessions(conn)
            db._sqlite_migrate_sessions(conn)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            stored = conn.execute("SELECT sessions.id, sessions.archived FROM sessions JOIN bookings "
                                  "ON bookings.session_id = sessions.id WHERE bookings.id = 99").fetchone()
            self.assertEqual(tuple(stored), (42, 0))

            insert = """INSERT INTO sessions
                (session_code, title, trainer, session_date, session_time, capacity, created_at)
                VALUES ('SES-906', 'New run', 'Test trainer', '2026-01-10', '16:00', 4, '2026-01-10 09:00:00')"""
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(insert)
            conn.execute("UPDATE sessions SET archived = 1 WHERE id = 42")
            conn.execute(insert)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions WHERE session_code = 'SES-906'").fetchone()[0], 2)

    def test_sqlite_backup_preserves_the_booking_at_snapshot_time(self):
        member = self.create_member("Backup")
        session = self.create_session("SES-910")
        booking = db.create_booking(session, member)
        self.assertTrue(booking["success"], booking)

        backup = db.create_backup("MANUAL")
        self.assertTrue(backup["success"], backup)
        snapshot = self.backup_directory / backup["filename"]
        audit = db.get_backups()[0]
        self.assertEqual((audit["filename"], audit["size_bytes"], audit["trigger_type"]),
                         (snapshot.name, snapshot.stat().st_size, "MANUAL"))
        self.assertTrue(db.cancel_booking(booking["booking_code"], member)["success"])

        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro", uri=True)) as copy:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            status = copy.execute("SELECT status FROM bookings WHERE booking_code = ?",
                                  (booking["booking_code"],)).fetchone()[0]
        self.assertEqual(status, "CONFIRMED")

    def test_json_backup_exports_the_schedule_and_registers_the_file(self):
        with patch.object(db, "USE_SQLITE", False):
            db.init_db()
            backup = db.create_backup("MANUAL")
            self.assertTrue(backup["success"], backup)
            snapshot = self.backup_directory / backup["filename"]
            stored = json.loads(snapshot.read_text(encoding="utf-8"))
            self.assertIn("SES-101", {item["session_code"] for item in stored["sessions"]})
            audit = db.get_backups()[0]
            self.assertEqual((audit["filename"], audit["size_bytes"]), (snapshot.name, snapshot.stat().st_size))

    def test_json_backup_reports_write_failure_without_an_audit_entry(self):
        blocked = self.database_path.parent / "backup-path-is-a-file"
        blocked.touch()
        with patch.multiple(db, USE_SQLITE=False, BACKUP_DIR=str(blocked)):
            db.init_db()
            backup = db.create_backup("MANUAL")
            self.assertFalse(backup["success"], backup)
            self.assertIn("Backup failed", backup["error"])
            self.assertEqual(db.get_backups(), [])

    def test_json_backup_keeps_the_previous_snapshot_if_replacing_it_fails(self):
        with patch.object(db, "USE_SQLITE", False):
            db.init_db()
            first = db.create_backup("MANUAL")
            self.assertTrue(first["success"], first)
            snapshot = self.backup_directory / first["filename"]
            saved_bytes = snapshot.read_bytes()

            with patch.object(db.os, "replace", side_effect=OSError("Cannot replace snapshot")):
                second = db.create_backup("MANUAL")

            self.assertFalse(second["success"], second)
            self.assertEqual(snapshot.read_bytes(), saved_bytes)
            self.assertEqual(list(self.backup_directory.iterdir()), [snapshot])
            self.assertEqual(len(db.get_backups()), 1)

    def test_cancellation_promotes_the_first_waitlisted_member(self):
        session = self.create_session("SES-911", capacity=1)
        booked_member = self.create_member("Booked")
        first_member = self.create_member("First")
        next_member = self.create_member("Next")
        booking = db.create_booking(session, booked_member)
        self.assertTrue(booking["success"], booking)

        for position, member in enumerate((first_member, next_member), start=1):
            queued = db.join_waitlist(session, member)
            self.assertTrue(queued["success"], queued)
            self.assertEqual(queued["position"], position)

        cancelled = db.cancel_booking(booking["booking_code"], booked_member)
        self.assertTrue(cancelled["success"], cancelled)
        self.assertTrue(cancelled["promoted"], cancelled)
        promoted = db.get_user_bookings(first_member)
        self.assertEqual([(item["session_id"], item["status"], item["source"]) for item in promoted],
                         [(session, "CONFIRMED", "WAITLIST")])
        self.assertEqual(db.get_user_waitlist(first_member), [])
        self.assertEqual([item["position"] for item in db.get_user_waitlist(next_member)], [1])
        self.assertEqual(db.get_session_by_id(session)["booked_count"], 1)

    def test_quiet_hours_double_booking_and_attendance_xp(self):
        for time, multiplier in (("11:59", 1), ("12:00", 2), ("16:59", 2), ("17:00", 1)):
            with self.subTest(time=time):
                self.assertEqual(db.xp_multiplier(time), multiplier)

        for status, extra_xp in (("CONFIRMED", 20), ("CHECKED_IN", 50), ("CANCELLED", 0)):
            with self.subTest(status=status):
                regular = db.compute_progress([{"status": status, "session_time": "17:00"}])
                quiet = db.compute_progress([{"status": status, "session_time": "14:00"}])
                self.assertEqual(quiet["xp"] - regular["xp"], extra_xp)
