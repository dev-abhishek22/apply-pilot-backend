from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import Resume, User
from local_api.routers.resumes import list_resumes


class ResumeListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.user = User(
            email="resumes@example.test",
            password_hash="x",
            display_name="Resume Owner",
        )
        self.db.add(self.user)
        self.db.flush()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_resume_pages_keep_active_version_first(self) -> None:
        started = datetime(2025, 1, 1)
        for index in range(5):
            self.db.add(
                Resume(
                    user_id=self.user.id,
                    original_filename=f"resume-{index}.pdf",
                    storage_path=f"/tmp/resume-{index}.pdf",
                    mime_type="application/pdf",
                    size_bytes=100 + index,
                    checksum_sha256=f"{index:064x}",
                    parse_status="parsed",
                    is_active=index == 0,
                    version=index + 1,
                    created_at=started + timedelta(days=index),
                )
            )
        self.db.commit()

        first = list_resumes(
            page=1,
            page_size=2,
            limit=None,
            user=self.user,
            db=self.db,
        )
        second = list_resumes(
            page=2,
            page_size=2,
            limit=None,
            user=self.user,
            db=self.db,
        )

        self.assertEqual(first["total"], 5)
        self.assertEqual(first["pages"], 3)
        self.assertEqual(first["page_size"], 2)
        self.assertTrue(first["items"][0].is_active)
        self.assertEqual(first["items"][1].original_filename, "resume-4.pdf")
        self.assertEqual(second["items"][0].original_filename, "resume-3.pdf")

    def test_legacy_limit_is_preserved(self) -> None:
        for index in range(3):
            self.db.add(
                Resume(
                    user_id=self.user.id,
                    original_filename=f"legacy-{index}.pdf",
                    storage_path=f"/tmp/legacy-{index}.pdf",
                    mime_type="application/pdf",
                    size_bytes=100,
                    checksum_sha256=f"{index + 10:064x}",
                    parse_status="parsed",
                    version=index + 1,
                )
            )
        self.db.commit()

        payload = list_resumes(
            page=1,
            page_size=1,
            limit=3,
            user=self.user,
            db=self.db,
        )
        self.assertEqual(payload["page_size"], 3)
        self.assertEqual(len(payload["items"]), 3)


if __name__ == "__main__":
    unittest.main()
