from __future__ import annotations

import asyncio
import base64
import json
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

from automation.queue import TaskEnvelope
from local_api.connection_tasks import connect_platform_handler
from tools.session import (
    LoginCancelledError,
    _looks_authenticated_url,
    _naukri_account_from_cookies,
    _naukri_authenticated_account,
    _wait_for_login_confirmation,
)


class FakePage:
    def __init__(self, urls: list[str], *, closed: bool = False):
        self._urls = urls
        self._reads = 0
        self._closed = closed

    @property
    def url(self) -> str:
        index = min(self._reads, len(self._urls) - 1)
        self._reads += 1
        return self._urls[index]

    def is_closed(self) -> bool:
        return self._closed


class LoginDetectionTests(unittest.TestCase):
    def test_authenticated_url_requires_platform_host_and_non_auth_path(self) -> None:
        self.assertFalse(
            _looks_authenticated_url("hirist", "https://www.hirist.tech/login")
        )
        self.assertFalse(
            _looks_authenticated_url(
                "glassdoor",
                "https://www.glassdoor.co.in/profile/login_input.htm",
            )
        )
        self.assertFalse(
            _looks_authenticated_url(
                "linkedin", "https://www.linkedin.com/checkpoint/challenge"
            )
        )
        self.assertFalse(
            _looks_authenticated_url("hirist", "https://accounts.google.com/signin")
        )
        self.assertFalse(
            _looks_authenticated_url("hirist", "https://hirist.tech.evil.test/jobs")
        )
        self.assertTrue(
            _looks_authenticated_url(
                "hirist", "https://www.hirist.tech/jobs?q=Python&from=login"
            )
        )

    def test_wait_detects_stable_authenticated_url(self) -> None:
        page = FakePage(
            [
                "https://www.hirist.tech/login",
                "https://www.hirist.tech/jobs?q=Python",
            ]
        )
        with patch("tools.session._terminal_entered", return_value=False):
            result = asyncio.run(
                _wait_for_login_confirmation(
                    "hirist",
                    page,  # type: ignore[arg-type]
                    timeout_seconds=0.2,
                    poll_interval=0.01,
                    stable_seconds=0.02,
                )
            )
        self.assertEqual(result, "detected")

    def test_wait_keeps_terminal_enter_as_fallback(self) -> None:
        page = FakePage(["https://www.hirist.tech/login"])
        with patch("tools.session._terminal_entered", return_value=True):
            result = asyncio.run(
                _wait_for_login_confirmation(
                    "hirist",
                    page,  # type: ignore[arg-type]
                    timeout_seconds=0.2,
                )
            )
        self.assertEqual(result, "terminal")

    def test_wait_reports_closed_browser_before_saving(self) -> None:
        page = FakePage(["https://www.hirist.tech/login"], closed=True)
        with self.assertRaisesRegex(RuntimeError, "closed before the session"):
            asyncio.run(
                _wait_for_login_confirmation(
                    "hirist",
                    page,  # type: ignore[arg-type]
                    timeout_seconds=0.2,
                )
            )

    def test_wait_stops_when_cancel_is_requested(self) -> None:
        page = FakePage(["https://www.hirist.tech/login"])

        async def cancelled() -> bool:
            return True

        with self.assertRaisesRegex(LoginCancelledError, "cancelled by the user"):
            asyncio.run(
                _wait_for_login_confirmation(
                    "hirist",
                    page,  # type: ignore[arg-type]
                    timeout_seconds=1,
                    cancel_requested=cancelled,
                )
            )

    def test_naukri_profile_identifies_authenticated_email(self) -> None:
        page = MagicMock()
        page.goto = AsyncMock()
        page.url = "https://www.naukri.com/mnjuser/profile"
        values = MagicMock()
        values.first.wait_for = AsyncMock()
        values.all_inner_texts = AsyncMock(
            return_value=["Mobile", "Actual.Account@example.com"]
        )
        page.locator.return_value = values
        context = MagicMock()
        context.cookies = AsyncMock(return_value=[])

        account, source = asyncio.run(
            _naukri_authenticated_account(page, context)
        )

        self.assertEqual(account, "actual.account@example.com")
        self.assertEqual(source, "profile_page")
        context.cookies.assert_not_awaited()

    def test_naukri_verified_cookie_claim_is_safe_fallback(self) -> None:
        claims = {
            "ud_email": "connected@example.com",
            "ud_emailVerified": True,
            "exp": time.time() + 60,
        }
        payload = base64.urlsafe_b64encode(
            json.dumps(claims).encode("utf-8")
        ).decode("ascii").rstrip("=")
        cookie = {
            "name": "nauk_at",
            "domain": ".naukri.com",
            "value": f"header.{payload}.signature",
        }

        self.assertEqual(
            _naukri_account_from_cookies([cookie]),
            "connected@example.com",
        )
        cookie["domain"] = ".evil.test"
        self.assertIsNone(_naukri_account_from_cookies([cookie]))


class ConnectionTaskTests(unittest.TestCase):
    def test_existing_session_drains_duplicate_without_opening_browser(self) -> None:
        task = TaskEnvelope(
            id=7,
            task_type="connect_platform",
            payload={"user_id": 11, "platform": "hirist"},
        )
        with (
            patch("local_api.connection_tasks.has_state", return_value=True),
            patch(
                "local_api.connection_tasks.session_path",
                return_value=Path("/tmp/hirist-session.json"),
            ),
            patch("local_api.connection_tasks._set_connection") as set_connection,
            patch(
                "local_api.connection_tasks.interactive_login",
                new_callable=AsyncMock,
            ) as interactive_login,
        ):
            result = asyncio.run(connect_platform_handler(task))

        interactive_login.assert_not_awaited()
        set_connection.assert_called_once_with(
            11,
            "hirist",
            status="connected",
            task_id=7,
        )
        self.assertTrue(result["already_connected"])
        self.assertEqual(result["platform"], "hirist")

    def test_cancelled_login_cleans_state_without_recording_an_error(self) -> None:
        task = TaskEnvelope(
            id=8,
            task_type="connect_platform",
            payload={"user_id": 11, "platform": "hirist"},
        )
        with (
            patch("local_api.connection_tasks.has_state", return_value=False),
            patch("local_api.connection_tasks._set_connection", return_value=True),
            patch("local_api.connection_tasks.clear_session_state") as clear_state,
            patch(
                "local_api.connection_tasks.interactive_login",
                new=AsyncMock(side_effect=LoginCancelledError("cancelled")),
            ),
        ):
            result = asyncio.run(connect_platform_handler(task))

        clear_state.assert_called_once_with("hirist")
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["success"])

    def test_cancel_racing_with_cookie_save_removes_saved_state(self) -> None:
        task = TaskEnvelope(
            id=9,
            task_type="connect_platform",
            payload={"user_id": 11, "platform": "hirist"},
        )
        with (
            patch("local_api.connection_tasks.has_state", return_value=False),
            patch("local_api.connection_tasks._set_connection", return_value=True),
            patch("local_api.connection_tasks.clear_session_state") as clear_state,
            patch(
                "local_api.connection_tasks._connection_task_cancelled",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "local_api.connection_tasks.interactive_login",
                new=AsyncMock(return_value={"success": True}),
            ),
        ):
            result = asyncio.run(connect_platform_handler(task))

        clear_state.assert_called_once_with("hirist")
        self.assertTrue(result["cancelled"])

    def test_verified_browser_account_is_forwarded_for_persistence(self) -> None:
        task = TaskEnvelope(
            id=10,
            task_type="connect_platform",
            payload={"user_id": 11, "platform": "naukri"},
        )
        with (
            patch(
                "local_api.connection_tasks.has_state",
                side_effect=[False, True],
            ),
            patch(
                "local_api.connection_tasks._set_connection",
                return_value=True,
            ) as set_connection,
            patch(
                "local_api.connection_tasks._connection_task_cancelled",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "local_api.connection_tasks.interactive_login",
                new=AsyncMock(
                    return_value={
                        "success": True,
                        "account_label": "actual@naukri.example",
                        "account_label_verified": True,
                    }
                ),
            ),
        ):
            asyncio.run(connect_platform_handler(task))

        self.assertEqual(
            set_connection.call_args_list,
            [
                call(11, "naukri", status="connecting", task_id=10),
                call(
                    11,
                    "naukri",
                    status="connected",
                    error=None,
                    task_id=10,
                    verified_account_label="actual@naukri.example",
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
