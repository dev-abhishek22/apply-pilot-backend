from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

from config import AppConfig
from tools.apply import _apply_naukri, _naukri_already_applied


def config() -> AppConfig:
    return AppConfig(
        name="Candidate",
        email="candidate@example.test",
        phone="0000000000",
        location="Gurugram, India",
        autofill={},
    )


class NaukriAlreadyAppliedTests(unittest.IsolatedAsyncioTestCase):
    async def test_detector_uses_page_evidence(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(return_value=True)

        self.assertTrue(await _naukri_already_applied(page))

    async def test_already_applied_precedes_missing_apply_button(self) -> None:
        page = MagicMock()
        page.query_selector = AsyncMock(return_value=None)
        page.evaluate = AsyncMock(return_value=True)

        result = await _apply_naukri(page, config(), "")

        self.assertTrue(result["success"])
        self.assertTrue(result["already_applied"])
        self.assertEqual(
            result["confirmation"],
            "Already applied to this job on Naukri",
        )
        self.assertEqual(result["qa_log"], [])
        self.assertEqual(page.evaluate.await_count, 1)

    async def test_missing_button_remains_failure_without_applied_evidence(self) -> None:
        page = MagicMock()
        page.query_selector = AsyncMock(return_value=None)
        page.evaluate = AsyncMock(side_effect=[False, False, False])

        result = await _apply_naukri(page, config(), "")

        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "No direct apply button found")
        self.assertEqual(result["qa_log"], [])


if __name__ == "__main__":
    unittest.main()
