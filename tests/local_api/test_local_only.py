from __future__ import annotations

import unittest

from local_api.main import is_loopback_client


class LocalOnlyTests(unittest.TestCase):
    def test_loopback_and_test_clients_are_allowed(self):
        self.assertTrue(is_loopback_client("127.0.0.1"))
        self.assertTrue(is_loopback_client("::1"))
        self.assertTrue(is_loopback_client("::ffff:127.0.0.1"))
        self.assertTrue(is_loopback_client("testclient"))

    def test_remote_or_missing_clients_are_rejected(self):
        self.assertFalse(is_loopback_client("192.168.1.10"))
        self.assertFalse(is_loopback_client("example.com"))
        self.assertFalse(is_loopback_client(None))


if __name__ == "__main__":
    unittest.main()
