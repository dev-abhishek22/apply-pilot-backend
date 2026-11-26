from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import ApplicationBatch, ApplicationBatchItem, JobMatch, Resume, User
from local_api.routers.workflow import legacy_applications, list_jobs


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = Session(engine, expire_on_commit=False)
        self.user = User(email="owner@example.test", password_hash="x", display_name="Owner")
        self.db.add(self.user)
        self.db.flush()

    def tearDown(self):
        self.db.close()

    def test_dynamic_readiness_refresh_and_confirmed_history_mapping(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as resume_file:
            resume_file.write(b"%PDF-test")
            resume_file.flush()
            resume = Resume(
                user_id=self.user.id,
                original_filename="resume.pdf",
                storage_path=resume_file.name,
                mime_type="application/pdf",
                size_bytes=9,
                checksum_sha256="a" * 64,
                parse_status="parsed",
                is_active=True,
            )
            job = JobMatch(
                user_id=self.user.id,
                platform="naukri",
                title="Backend Engineer",
                company="Example",
                source_url="https://example.test/job",
                url_hash="b" * 64,
                apply_mode="auto",
                recommendation_state="recommended",
                automation_ready=False,
                match_explanation={"blockers": ["missing_active_resume", "platform_not_connected"]},
                review_status="new",
            )
            self.db.add_all([resume, job])
            self.db.commit()
            with patch("local_api.routers.workflow.has_state", return_value=True):
                rows = list_jobs(
                    recommendation=None,
                    review_status=None,
                    platform=None,
                    min_score=0,
                    limit=100,
                    user=self.user,
                    db=self.db,
                )
            self.assertTrue(rows[0].automation_ready)
            self.assertEqual(rows[0].match_explanation["blockers"], [])

            batch = ApplicationBatch(user_id=self.user.id, resume_id=resume.id, status="completed", total_count=1, completed_count=1, successful_count=1)
            self.db.add(batch)
            self.db.flush()
            self.db.add(ApplicationBatchItem(batch_id=batch.id, job_match_id=job.id, status="confirmed"))
            self.db.commit()
            history = legacy_applications(limit=100, user=self.user, db=self.db)
            self.assertEqual(history[0]["status"], "applied")


if __name__ == "__main__":
    unittest.main()
