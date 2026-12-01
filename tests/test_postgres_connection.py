import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api import _pg as postgres


class PostgresConnectionTests(unittest.TestCase):
    def test_storage_functions_use_the_configured_connection(self):
        namespace = {"APP_UTC_OFFSET_HOURS": 5}
        database_url = "postgresql://db.example.test:6543/gym_test"

        with patch.multiple(postgres, H=None, DATABASE_URL=None):
            postgres.bind(namespace, database_url)
            self.assertIs(namespace["init_db"], postgres.init_db)
            self.assertIs(namespace["create_backup"], postgres.create_backup)
            self.assertEqual(postgres.H.APP_UTC_OFFSET_HOURS, 5)

            # Exercise the driver call without reaching a real database.
            with patch.object(postgres.psycopg, "connect") as connect:
                self.assertIs(postgres._connect(), connect.return_value)
                connect.assert_called_once_with(
                    database_url,
                    row_factory=postgres.dict_row,
                    prepare_threshold=None,
                    connect_timeout=10,
                )

    def test_failed_postgres_export_never_creates_a_backup_log(self):
        helpers = SimpleNamespace(
            BACKUP_DIR="backups",
            _now=lambda: datetime(2026, 1, 10, 9),
            _write_backup_file=Mock(side_effect=OSError("Cannot write snapshot")),
        )
        with patch.object(postgres, "H", helpers), patch.object(postgres, "_connect") as connect:
            connection = connect.return_value.__enter__.return_value
            cursor = connection.cursor.return_value.__enter__.return_value
            cursor.fetchall.return_value = []
            result = postgres.create_backup()

        self.assertFalse(result["success"], result)
        self.assertIn("Cannot write snapshot", result["error"])
        helpers._write_backup_file.assert_called_once()
        for call in cursor.execute.call_args_list:
            self.assertNotIn("INSERT INTO backup_logs", call.args[0])
