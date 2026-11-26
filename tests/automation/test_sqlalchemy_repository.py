from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from automation.sqlalchemy_repository import (
    SQLAlchemyApplicationPersistence,
    _number,
    _safe_web_url,
)
from local_api.database import Base
from local_api.models import (
    ApplicationBatch,
    ApplicationBatchItem,
    ApplicationEvent,
    JobMatch,
    Resume,
    User,
)


class SQLAlchemyApplicationPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.Session.begin() as db:
            db.add(
                User(
                    id=1,
                    email="owner@example.test",
                    password_hash="not-used-in-this-test",
                    display_name="Owner",
                )
            )
            db.add(
                Resume(
                    id=2,
                    user_id=1,
                    original_filename="resume.pdf",
                    storage_path="/private/tmp/resume.pdf",
                    mime_type="application/pdf",
                    size_bytes=100,
                    checksum_sha256="a" * 64,
                    parse_status="parsed",
                    is_active=True,
                    version=1,
                )
            )
            db.add(
                JobMatch(
                    id=3,
                    user_id=1,
                    platform="linkedin",
                    title="Backend Engineer",
                    company="Example",
                    source_url="https://linkedin.example/jobs/3",
                    url_hash="b" * 64,
                    apply_mode="auto",
                    match_score=Decimal("0.800"),
                    recommendation_state="recommended",
                    automation_ready=True,
                    review_status="queued",
                )
            )
            db.add(
                ApplicationBatch(
                    id=4,
                    user_id=1,
                    resume_id=2,
                    status="queued",
                    headless=True,
                    total_count=1,
                )
            )
            db.add(
                ApplicationBatchItem(
                    id=5,
                    batch_id=4,
                    job_match_id=3,
                    status="queued",
                )
            )

    def tearDown(self) -> None:
        self.engine.dispose()

    def persistence(self) -> SQLAlchemyApplicationPersistence:
        return SQLAlchemyApplicationPersistence(user_id=1)

    def test_external_redirect_is_persisted_for_manual_application(self):
        persistence = self.persistence()
        with patch(
            "automation.sqlalchemy_repository.SessionLocal", self.Session
        ):
            persistence._batch_started(4)
            persistence._record_outcome(
                4,
                {
                    "id": 3,
                    "platform": "linkedin",
                    "apply_url": "https://linkedin.example/jobs/3",
                    "external_url": "https://careers.example/jobs/42/apply",
                    "outcome_status": "manual_required",
                    "attention_reason": "External application",
                },
            )
            persistence._batch_finished(4, {})

        with self.Session() as db:
            job = db.get(JobMatch, 3)
            item = db.get(ApplicationBatchItem, 5)
            event = db.scalar(select(ApplicationEvent))
            self.assertEqual(
                job.external_apply_url,
                "https://careers.example/jobs/42/apply",
            )
            self.assertEqual(job.apply_mode, "external")
            self.assertEqual(job.recommendation_state, "manual_required")
            self.assertFalse(job.automation_ready)
            self.assertEqual(job.review_status, "manual_required")
            self.assertEqual(item.status, "manual_required")
            self.assertEqual(
                event.event_data["external_apply_url"],
                "https://careers.example/jobs/42/apply",
            )

    def test_skipped_item_leaves_queue_in_saved_terminal_state(self):
        persistence = self.persistence()
        with patch(
            "automation.sqlalchemy_repository.SessionLocal", self.Session
        ):
            persistence._batch_started(4)
            persistence._record_outcome(
                4,
                {
                    "id": 3,
                    "apply_url": "https://linkedin.example/jobs/3",
                    "outcome_status": "skipped",
                    "attention_reason": "Company cap reached",
                },
            )
            persistence._batch_finished(4, {})

        with self.Session() as db:
            job = db.get(JobMatch, 3)
            item = db.get(ApplicationBatchItem, 5)
            batch = db.get(ApplicationBatch, 4)
            self.assertEqual(item.status, "skipped")
            self.assertEqual(job.review_status, "saved")
            self.assertEqual(batch.completed_count, 1)
            self.assertEqual(batch.status, "completed")

    def test_batch_failure_terminalizes_every_running_item(self):
        persistence = self.persistence()
        with patch(
            "automation.sqlalchemy_repository.SessionLocal", self.Session
        ):
            persistence._batch_started(4)
            persistence._batch_failed(4, "Browser crashed")

        with self.Session() as db:
            job = db.get(JobMatch, 3)
            item = db.get(ApplicationBatchItem, 5)
            batch = db.get(ApplicationBatch, 4)
            self.assertEqual(item.status, "needs_attention")
            self.assertEqual(item.error, "Browser crashed")
            self.assertEqual(job.review_status, "needs_attention")
            self.assertEqual(batch.status, "needs_attention")
            self.assertEqual(batch.completed_count, 1)
            self.assertEqual(batch.attention_count, 1)
            self.assertEqual(batch.failed_count, 0)


class RepositoryHelperTests(unittest.TestCase):
    def test_numeric_values_remain_numeric(self):
        self.assertEqual(_number("0.825"), Decimal("0.825"))
        self.assertEqual(_number(2), Decimal("2"))
        self.assertIsNone(_number("not-a-number"))

    def test_only_http_urls_are_kept(self):
        self.assertEqual(_safe_web_url("https://example.test/job/1"), "https://example.test/job/1")
        self.assertIsNone(_safe_web_url("javascript:alert(1)"))
        self.assertIsNone(_safe_web_url("missing://job"))


if __name__ == "__main__":
    unittest.main()
