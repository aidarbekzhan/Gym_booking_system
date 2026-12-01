import unittest
from unittest.mock import patch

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
