from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import application_preview


class ApplicationPreviewStorageTests(unittest.TestCase):
    def test_store_read_delete_and_owner_only_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            application_preview,
            "PREVIEW_DIR",
            Path(directory) / "previews",
        ):
            path = application_preview.store_application_preview(7, b"jpeg-data")
            preview = application_preview.read_application_preview(7)

            self.assertEqual(path.name, "batch-7.jpg")
            self.assertEqual(preview.content, b"jpeg-data")
            self.assertGreater(preview.updated_at_ns, 0)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

            application_preview.delete_application_preview(7)
            self.assertIsNone(application_preview.read_application_preview(7))

    def test_invalid_and_oversized_frames_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            application_preview,
            "PREVIEW_DIR",
            Path(directory),
        ):
            with self.assertRaises(ValueError):
                application_preview.store_application_preview(0, b"frame")
            with self.assertRaises(ValueError):
                application_preview.store_application_preview(1, b"")
            with self.assertRaises(ValueError):
                application_preview.store_application_preview(
                    1,
                    b"x" * (application_preview.MAX_PREVIEW_BYTES + 1),
                )

    def test_prune_removes_only_expired_frames(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            application_preview,
            "PREVIEW_DIR",
            Path(directory),
        ), patch.dict(
            os.environ,
            {"JOB_APPLY_PREVIEW_RETENTION_SECONDS": "60"},
        ):
            old = application_preview.store_application_preview(1, b"old")
            current = application_preview.store_application_preview(2, b"current")
            now = time.time()
            os.utime(old, (now - 120, now - 120))

            application_preview.prune_application_previews(now=now)

            self.assertFalse(old.exists())
            self.assertTrue(current.exists())

    def test_read_does_not_serve_an_expired_frame(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            application_preview,
            "PREVIEW_DIR",
            Path(directory),
        ), patch.dict(
            os.environ,
            {"JOB_APPLY_PREVIEW_RETENTION_SECONDS": "60"},
        ):
            path = application_preview.store_application_preview(1, b"old")
            old = time.time() - 120
            os.utime(path, (old, old))

            self.assertIsNone(application_preview.read_application_preview(1))
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
