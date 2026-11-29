from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import AutomationTask, JobMatch, Resume, User
from local_api.routers.workflow import create_batch
from local_api.schemas import ApplicationBatchCreate, JobRead


class NeedsReviewQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.user = User(
            email="review-owner@example.test",
            password_hash="x",
            display_name="Review Owner",
        )
        self.db.add(self.user)
        self.db.flush()
        self.resume_file = tempfile.NamedTemporaryFile(suffix=".pdf")
        self.resume_file.write(b"%PDF-test")
        self.resume_file.flush()
        self.resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path=self.resume_file.name,
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="a" * 64,
            parse_status="parsed",
            is_active=True,
        )
        self.db.add(self.resume)
        self.db.flush()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.resume_file.close()

    def _job(self, *, blocker: str | None = None) -> JobMatch:
        url = f"https://example.test/jobs/{blocker or 'soft-review'}"
        first_seen = datetime(2026, 11, 20, 9, 30)
        row = JobMatch(
            user_id=self.user.id,
            platform="naukri",
            title="Backend Engineer",
            company="Example",
            source_url=url,
            url_hash=hashlib.sha256(url.encode()).hexdigest(),
            apply_mode="auto",
            match_score=0.82,
            recommendation_state="needs_review",
            automation_ready=blocker is None,
            match_explanation={"blockers": [blocker] if blocker else []},
            warning_reasons=["experience_above_preference"],
            review_status="new",
            first_seen_at=first_seen,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def test_explicit_approval_queues_soft_review_atomically(self) -> None:
        job = self._job()
        self.db.commit()

        with patch("local_api.routers.workflow.has_state", return_value=True):
            batch = create_batch(
                ApplicationBatchCreate(
                    job_ids=[job.id],
                    resume_id=self.resume.id,
                    approve_needs_review=True,
                ),
                user=self.user,
                db=self.db,
            )

        self.db.refresh(job)
        self.assertEqual(batch.status, "queued")
        self.assertTrue(job.user_override)
        self.assertEqual(job.user_decision, "apply_anyway")
        self.assertEqual(job.recommendation_state, "recommended")
        self.assertEqual(job.review_status, "queued")
        task = self.db.scalar(
            select(AutomationTask).where(AutomationTask.task_type == "apply_batch")
        )
        self.assertIsNotNone(task)
        self.assertEqual(task.payload["max_per_company"], 10)

    def test_default_request_still_rejects_unapproved_review(self) -> None:
        job = self._job()
        self.db.commit()

        with (
            patch("local_api.routers.workflow.has_state", return_value=True),
            self.assertRaises(HTTPException) as error,
        ):
            create_batch(
                ApplicationBatchCreate(job_ids=[job.id], resume_id=self.resume.id),
                user=self.user,
                db=self.db,
            )

        self.assertEqual(error.exception.status_code, 409)
        self.assertIn(
            "needs_review_approval_required",
            error.exception.detail["reasons"][str(job.id)],
        )
        self.assertFalse(job.user_override)

    def test_explicit_approval_never_bypasses_hard_blocker(self) -> None:
        job = self._job(blocker="experience_hard_limit")
        self.db.commit()

        with (
            patch("local_api.routers.workflow.has_state", return_value=True),
            self.assertRaises(HTTPException) as error,
        ):
            create_batch(
                ApplicationBatchCreate(
                    job_ids=[job.id],
                    resume_id=self.resume.id,
                    approve_needs_review=True,
                ),
                user=self.user,
                db=self.db,
            )

        self.assertEqual(error.exception.status_code, 409)
        self.assertIn(
            "experience_hard_limit",
            error.exception.detail["reasons"][str(job.id)],
        )
        self.assertFalse(job.user_override)

    def test_mixed_selection_does_not_partially_approve(self) -> None:
        approvable = self._job()
        blocked = self._job(blocker="experience_hard_limit")
        self.db.commit()

        with (
            patch("local_api.routers.workflow.has_state", return_value=True),
            self.assertRaises(HTTPException),
        ):
            create_batch(
                ApplicationBatchCreate(
                    job_ids=[approvable.id, blocked.id],
                    resume_id=self.resume.id,
                    approve_needs_review=True,
                ),
                user=self.user,
                db=self.db,
            )

        self.assertFalse(approvable.user_override)
        self.assertIsNone(approvable.user_decision)
        self.assertFalse(blocked.user_override)

    def test_dismissed_job_must_be_restored_before_queueing(self) -> None:
        job = self._job()
        job.recommendation_state = "recommended"
        job.review_status = "dismissed"
        job.user_decision = "dismiss"
        self.db.commit()

        with self.assertRaises(HTTPException) as error:
            create_batch(
                ApplicationBatchCreate(job_ids=[job.id], resume_id=self.resume.id),
                user=self.user,
                db=self.db,
            )

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(
            error.exception.detail["message"],
            "Restore dismissed jobs before queueing them",
        )
        self.assertEqual(error.exception.detail["job_ids"], [job.id])

    def test_job_response_exposes_original_discovery_timestamp(self) -> None:
        job = self._job()
        self.db.commit()
        response = JobRead.model_validate(job)
        self.assertEqual(response.first_seen_at, datetime(2026, 11, 20, 9, 30))
        self.assertLessEqual(response.first_seen_at, response.created_at)


if __name__ == "__main__":
    unittest.main()
