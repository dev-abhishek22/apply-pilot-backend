from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from tools.tracker import _mysql_settings


class TrackerSettingsTests(unittest.TestCase):
    def test_database_url_and_sqlalchemy_use_the_same_mysql_target(self):
        with patch.dict(
            os.environ,
            {
                "JOB_APPLY_DATABASE_URL": "mysql+mysqlconnector://user:p%40ss@db.example:3307/jobs",
                "JOB_APPLY_DB_SSL_DISABLED": "true",
            },
            clear=False,
        ):
            settings = _mysql_settings()
        self.assertEqual(settings["host"], "db.example")
        self.assertEqual(settings["port"], 3307)
        self.assertEqual(settings["database"], "jobs")
        self.assertEqual(settings["user"], "user")
        self.assertEqual(settings["password"], "p@ss")
        self.assertTrue(settings["ssl_disabled"])


if __name__ == "__main__":
    unittest.main()
