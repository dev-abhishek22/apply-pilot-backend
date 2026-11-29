from __future__ import annotations

import unittest

from fastapi import Response

from local_api.routers.auth import _cookie
from local_api.schemas import LoginRequest
from local_api.settings import settings


class AuthSessionTests(unittest.TestCase):
    def test_login_request_defaults_to_browser_session(self) -> None:
        request = LoginRequest(email="owner@example.com", password="password")
        self.assertFalse(request.remember_me)

    def test_remembered_cookie_persists_for_configured_ttl(self) -> None:
        response = Response()
        _cookie(response, "token", remember_me=True)

        header = response.headers["set-cookie"]
        self.assertIn(f"Max-Age={settings.token_ttl_days * 86400}", header)
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)

    def test_unremembered_cookie_expires_with_browser_session(self) -> None:
        response = Response()
        _cookie(response, "token", remember_me=False)

        header = response.headers["set-cookie"]
        self.assertNotIn("Max-Age=", header)
        self.assertNotIn("expires=", header.lower())
        self.assertIn("HttpOnly", header)


if __name__ == "__main__":
    unittest.main()
