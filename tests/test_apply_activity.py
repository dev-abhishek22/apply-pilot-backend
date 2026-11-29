from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from tools.apply import _emit_preview_frame, bulk_apply


class _PlaywrightContext:
    def __init__(self, playwright):
        self.playwright = playwright

    async def __aenter__(self):
        return self.playwright

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class BulkApplyActivityTests(unittest.IsolatedAsyncioTestCase):
    def worker_patches(self, apply_side_effect):
        context = MagicMock()
        browser = SimpleNamespace(
            new_context=AsyncMock(return_value=context),
            close=AsyncMock(),
        )
        playwright = SimpleNamespace(
            firefox=SimpleNamespace(launch=AsyncMock(return_value=browser))
        )
        config = SimpleNamespace(
            autofill={"avoid_companies": []},
            headless=True,
            resume_exists=True,
            resume_path="/tmp/resume.pdf",
        )
        return (
            patch("tools.apply.load_config", return_value=config),
            patch("tools.apply.is_already_applied", return_value=False),
            patch(
                "tools.apply.count_recent_applications_for_company",
                return_value=0,
            ),
            patch("tools.apply.record_application"),
            patch("tools.apply.load_cookies", AsyncMock()),
            patch("tools.apply.save_cookies_from_context", AsyncMock()),
            patch(
                "tools.apply.async_playwright",
                return_value=_PlaywrightContext(playwright),
            ),
            patch("tools.apply._apply_in_tab", side_effect=apply_side_effect),
            patch("tools.apply.asyncio.sleep", AsyncMock()),
        )

    async def test_callback_precedes_each_real_application_attempt(self):
        trace: list[tuple[str, int | str]] = []

        async def on_started(event):
            trace.append(("started", event["position"]))
            self.assertEqual(event["total"], 2)

        async def apply(_context, url, _platform, _config, _cover_note):
            trace.append(("apply", url))
            return {"success": True, "confirmation": "Submitted"}

        jobs = [
            {
                "id": 11,
                "platform": "naukri",
                "title": "Backend Engineer",
                "company": "Example One",
                "apply_url": "https://example.test/jobs/11",
            },
            {
                "id": 12,
                "platform": "hirist",
                "title": "Python Engineer",
                "company": "Example Two",
                "apply_url": "https://example.test/jobs/12",
            },
        ]
        patches = self.worker_patches(apply)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], patches[6], patches[7], patches[8]:
            result = await bulk_apply(
                jobs,
                max_applications=2,
                dry_run=False,
                progress_callback=on_started,
            )

        self.assertEqual(
            trace,
            [
                ("started", 1),
                ("apply", "https://example.test/jobs/11"),
                ("started", 2),
                ("apply", "https://example.test/jobs/12"),
            ],
        )
        self.assertEqual(result["summary"]["applied"], 2)

    async def test_callback_failure_does_not_block_application(self):
        async def broken_callback(_event):
            raise RuntimeError("activity store unavailable")

        apply = AsyncMock(
            return_value={"success": True, "confirmation": "Submitted"}
        )
        patches = self.worker_patches(apply)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], patches[6], patches[7], patches[8]:
            result = await bulk_apply(
                [
                    {
                        "id": 11,
                        "platform": "naukri",
                        "title": "Backend Engineer",
                        "company": "Example",
                        "apply_url": "https://example.test/jobs/11",
                    }
                ],
                max_applications=1,
                dry_run=False,
                progress_callback=broken_callback,
            )

        apply.assert_awaited_once()
        self.assertEqual(result["summary"]["applied"], 1)

    async def test_preview_callback_receives_frame_and_job_context(self):
        previews: list[tuple[bytes, dict]] = []

        async def apply(
            _context,
            _url,
            _platform,
            _config,
            _cover_note,
            *,
            preview_callback,
        ):
            await preview_callback(b"jpeg-frame")
            return {"success": True, "confirmation": "Submitted"}

        async def on_preview(frame, event):
            previews.append((frame, dict(event)))

        patches = self.worker_patches(apply)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], patches[6], patches[7], patches[8]:
            await bulk_apply(
                [
                    {
                        "id": 11,
                        "platform": "naukri",
                        "title": "Backend Engineer",
                        "company": "Example",
                        "apply_url": "https://example.test/jobs/11",
                    }
                ],
                max_applications=1,
                dry_run=False,
                preview_callback=on_preview,
            )

        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0][0], b"jpeg-frame")
        self.assertEqual(previews[0][1]["job_match_id"], 11)
        self.assertEqual(previews[0][1]["position"], 1)

    async def test_preview_callback_failure_is_isolated(self):
        page = MagicMock()
        page.screenshot = AsyncMock(return_value=b"jpeg-frame")

        async def broken_callback(_frame):
            raise RuntimeError("preview storage unavailable")

        await _emit_preview_frame(page, broken_callback)

        page.screenshot.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
