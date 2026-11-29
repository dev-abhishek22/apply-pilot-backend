from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from automation.sqlalchemy_repository import (
    SQLAlchemyApplicationPersistence,
    SQLAlchemyTaskRepository,
    _number,
    _safe_web_url,
)
from local_api.database import Base
from local_api.models import (
    ApplicationBatch,
    ApplicationBatchItem,
    ApplicationEvent,
    ApplicationFormAnswer,
    AutomationTask,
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

    def test_item_start_creates_live_application_event(self):
        persistence = self.persistence()
        with patch(
            "automation.sqlalchemy_repository.SessionLocal", self.Session
        ):
            persistence._batch_started(4)
            persistence._item_started(
                4,
                {
                    "job_match_id": 3,
                    "platform": "linkedin",
                    "title": "Backend Engineer",
                    "company": "Example",
                    "location": "Gurugram",
                    "apply_url": "https://linkedin.example/jobs/3",
                    "position": 1,
                    "total": 1,
                },
            )

        with self.Session() as db:
            job = db.get(JobMatch, 3)
            item = db.get(ApplicationBatchItem, 5)
            event = db.scalar(
                select(ApplicationEvent).where(
                    ApplicationEvent.status == "applying"
                )
            )
            self.assertEqual(job.review_status, "applying")
            self.assertEqual(item.status, "running")
            self.assertIsNotNone(event)
            self.assertEqual(event.batch_item_id, 5)
            self.assertEqual(event.event_data["job_match_id"], 3)
            self.assertEqual(event.event_data["position"], 1)
            self.assertEqual(event.event_data["total"], 1)
            self.assertEqual(event.event_data["platform"], "linkedin")

    def test_outcome_persists_safe_form_answers_with_attempt_context(self):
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
                    "outcome_status": "confirmed",
                    "confirmation": "Submitted",
                    "qa_log": [
                        {
                            "question": "How many years of Node.js experience? *",
                            "answer": "3",
                            "type": "number",
                            "answer_source": "profile_skill",
                            "confidence": 0.95,
                        },
                        {
                            "question": "What active security clearance do you hold?",
                            "answer": "None",
                            "type": "text",
                        },
                        {
                            "question": "Account password",
                            "answer": "must-never-be-saved",
                            "type": "password",
                        },
                        {
                            "question": "Enter the OTP verification code",
                            "answer": "123456",
                            "type": "text",
                        },
                        {
                            "question": "Describe a production incident you resolved",
                            "answer": "",
                            "type": "text",
                            "answer_status": "unanswered",
                        },
                    ],
                },
            )

        with self.Session() as db:
            rows = db.scalars(
                select(ApplicationFormAnswer).order_by(
                    ApplicationFormAnswer.sequence_number
                )
            ).all()
            self.assertEqual(len(rows), 3)
            first, second, third = rows
            self.assertEqual(first.user_id, 1)
            self.assertEqual(first.batch_id, 4)
            self.assertEqual(first.batch_item_id, 5)
            self.assertEqual(first.job_match_id, 3)
            self.assertEqual(first.platform, "linkedin")
            self.assertEqual(first.answer, "3")
            self.assertEqual(first.field_type, "number")
            self.assertEqual(first.answer_source, "profile_skill")
            self.assertEqual(first.confidence, Decimal("0.9500"))
            self.assertEqual(first.application_outcome, "confirmed")
            self.assertEqual(first.attempt_number, 1)
            self.assertEqual(first.sequence_number, 1)
            self.assertEqual(first.review_status, "unreviewed")
            self.assertEqual(
                first.normalized_question,
                "how many years of node.js experience?",
            )
            self.assertEqual(second.sequence_number, 2)
            self.assertIn("security clearance", second.normalized_question)
            self.assertEqual(third.sequence_number, 3)
            self.assertEqual(third.answer_status, "unanswered")
            self.assertIsNone(third.answer)
            self.assertEqual(third.answer_source, "unresolved")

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


class CancelledTaskTests(unittest.TestCase):
    def test_late_worker_result_cannot_overwrite_cancelled_status(self) -> None:
        engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions.begin() as db:
            db.add(
                User(
                    id=21,
                    email="cancelled@example.test",
                    password_hash="not-used",
                    display_name="Cancelled",
                )
            )
            db.add(
                AutomationTask(
                    id=22,
                    user_id=21,
                    task_type="connect_platform",
                    status="cancelled",
                    payload={"user_id": 21, "platform": "hirist"},
                )
            )

        with patch("automation.sqlalchemy_repository.SessionLocal", sessions):
            SQLAlchemyTaskRepository._complete_task(22, {"success": True})
            SQLAlchemyTaskRepository._fail_task(22, "late failure", False)

        with sessions() as db:
            task = db.get(AutomationTask, 22)
            self.assertEqual(task.status, "cancelled")
            self.assertEqual(task.result, {})
            self.assertIsNone(task.error)
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
