from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from automation.pipeline import canonical_job_url
from local_api.database import Base
from local_api.models import (
    ApplicationBatch,
    ApplicationBatchItem,
    ApplicationEvent,
    AutomationTask,
    JobMatch,
    LegacyApplication,
    LegacyBase,
    Resume,
    User,
)
from local_api.routers.workflow import retry_application
from local_api.schemas import ApplicationRetryRequest


class ApplicationRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.user = User(
            email="retry-owner@example.com",
            password_hash="x",
            display_name="Retry Owner",
        )
        self.db.add(self.user)
        self.db.flush()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def _job(self, url: str = "https://example.com/jobs/backend") -> JobMatch:
        normalized = canonical_job_url(url)
        job = JobMatch(
            user_id=self.user.id,
            platform="naukri",
            title="Backend Engineer",
            company="Example",
            source_url=url,
            url_hash=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
            apply_mode="auto",
            match_score=0.9,
            recommendation_state="recommended",
            automation_ready=True,
            match_explanation={"blockers": []},
            warning_reasons=[],
            review_status="failed",
        )
        self.db.add(job)
        self.db.flush()
        return job

    def _resume(self, path: str) -> Resume:
        resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path=path,
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="a" * 64,
            parse_status="parsed",
            is_active=True,
        )
        self.db.add(resume)
        self.db.flush()
        return resume

    def _attempt(
        self,
        job: JobMatch,
        resume: Resume,
        status: str,
        *,
        batch_status: str = "completed",
    ) -> ApplicationBatchItem:
        batch = ApplicationBatch(
            user_id=self.user.id,
            resume_id=resume.id,
            status=batch_status,
            headless=True,
            total_count=1,
            completed_count=1 if batch_status not in {"queued", "running"} else 0,
            failed_count=1 if status == "failed" else 0,
            attention_count=1 if status == "needs_attention" else 0,
            successful_count=1 if status == "confirmed" else 0,
        )
        self.db.add(batch)
        self.db.flush()
        item = ApplicationBatchItem(
            batch_id=batch.id,
            job_match_id=job.id,
            status=status,
            error="browser interrupted" if status != "confirmed" else None,
        )
        self.db.add(item)
        self.db.flush()
        return item

    def test_failed_batch_attempt_creates_new_headless_batch_and_audit_event(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as resume_file:
            resume_file.write(b"%PDF-test")
            resume_file.flush()
            resume = self._resume(resume_file.name)
            job = self._job()
            original = self._attempt(job, resume, "failed")
            self.db.commit()

            with patch("local_api.routers.workflow.has_state", return_value=True):
                retry = retry_application(
                    f"batch-{original.id}",
                    ApplicationRetryRequest(),
                    user=self.user,
                    db=self.db,
                )
                with self.assertRaises(HTTPException) as duplicate:
                    retry_application(
                        f"batch-{original.id}",
                        ApplicationRetryRequest(),
                        user=self.user,
                        db=self.db,
                    )
                self.assertEqual(duplicate.exception.status_code, 409)

        self.assertNotEqual(retry.id, original.batch_id)
        self.assertTrue(retry.headless)
        self.assertEqual(retry.total_count, 1)
        self.assertEqual(retry.status, "queued")
        self.db.refresh(original)
        self.assertEqual(original.status, "failed")
        self.assertEqual(original.error, "browser interrupted")
        event = self.db.scalar(
            select(ApplicationEvent).where(
                ApplicationEvent.batch_item_id == original.id,
                ApplicationEvent.status == "retry_queued",
            )
        )
        self.assertIsNotNone(event)
        self.assertEqual(event.event_data["retry_batch_id"], retry.id)
        task = self.db.scalar(
            select(AutomationTask).where(
                AutomationTask.task_type == "apply_batch",
                AutomationTask.user_id == self.user.id,
            )
        )
        self.assertEqual(task.payload["batch_id"], retry.id)
        self.assertTrue(task.payload["headless"])
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(ApplicationBatch)),
            2,
        )

    def test_attention_retry_requires_explicit_duplicate_risk_acknowledgement(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as resume_file:
            resume_file.write(b"%PDF-test")
            resume_file.flush()
            resume = self._resume(resume_file.name)
            job = self._job()
            original = self._attempt(job, resume, "needs_attention")
            self.db.commit()

            with self.assertRaises(HTTPException) as rejected:
                retry_application(
                    f"batch-{original.id}",
                    ApplicationRetryRequest(),
                    user=self.user,
                    db=self.db,
                )
            self.assertEqual(rejected.exception.status_code, 409)
            self.assertTrue(rejected.exception.detail["requires_acknowledgement"])
            self.assertEqual(
                self.db.scalar(select(func.count()).select_from(AutomationTask)),
                0,
            )

            with patch("local_api.routers.workflow.has_state", return_value=True):
                retry = retry_application(
                    f"batch-{original.id}",
                    ApplicationRetryRequest(acknowledge_uncertain=True),
                    user=self.user,
                    db=self.db,
                )
            self.assertEqual(retry.status, "queued")

    def test_retry_rejects_confirmed_or_already_active_job(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as resume_file:
            resume_file.write(b"%PDF-test")
            resume_file.flush()
            resume = self._resume(resume_file.name)
            confirmed_job = self._job("https://example.com/jobs/confirmed")
            confirmed = self._attempt(confirmed_job, resume, "confirmed")
            active_job = self._job("https://example.com/jobs/active")
            failed = self._attempt(active_job, resume, "failed")
            self._attempt(active_job, resume, "queued", batch_status="queued")
            self.db.commit()

            with self.assertRaises(HTTPException) as applied_error:
                retry_application(
                    f"batch-{confirmed.id}",
                    ApplicationRetryRequest(),
                    user=self.user,
                    db=self.db,
                )
            self.assertEqual(applied_error.exception.status_code, 409)

            with (
                patch("local_api.routers.workflow.has_state", return_value=True),
                self.assertRaises(HTTPException) as active_error,
            ):
                retry_application(
                    f"batch-{failed.id}",
                    ApplicationRetryRequest(),
                    user=self.user,
                    db=self.db,
                )
            self.assertEqual(active_error.exception.status_code, 409)
            self.assertIn("already queued", str(active_error.exception.detail))

    def test_legacy_failed_attempt_resolves_by_canonical_url(self) -> None:
        LegacyBase.metadata.create_all(self.engine)
        with tempfile.NamedTemporaryFile(suffix=".pdf") as resume_file:
            resume_file.write(b"%PDF-test")
            resume_file.flush()
            resume = self._resume(resume_file.name)
            job = self._job("https://example.com/jobs/legacy")
            legacy = LegacyApplication(
                id=91,
                job_title=job.title,
                company=job.company,
                platform=job.platform,
                apply_url="https://example.com/jobs/legacy?utm_source=old-runner",
                status="failed",
                applied_at=datetime(2025, 1, 1),
            )
            self.db.add(legacy)
            self.db.commit()

            with patch("local_api.routers.workflow.has_state", return_value=True):
                retry = retry_application(
                    "legacy-91",
                    ApplicationRetryRequest(),
                    user=self.user,
                    db=self.db,
                )
            self.assertEqual(retry.status, "queued")
            self.assertEqual(retry.total_count, 1)


if __name__ == "__main__":
    unittest.main()
