from __future__ import annotations

import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import (
    ApplicationBatch,
    ApplicationBatchItem,
    AutomationTask,
    JobMatch,
    PlatformConnection,
    Resume,
    SearchRun,
    User,
)
from local_api.recovery import reconcile_interrupted_work


class RecoveryTests(unittest.TestCase):
    def test_running_work_becomes_needs_attention_after_restart(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        with sessions.begin() as db:
            user = User(email="owner@example.test", password_hash="x", display_name="Owner")
            db.add(user)
            db.flush()
            resume = Resume(
                user_id=user.id,
                original_filename="resume.pdf",
                storage_path="/tmp/resume.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                checksum_sha256="a" * 64,
                parse_status="parsed",
                is_active=True,
            )
            run = SearchRun(user_id=user.id, status="running", keywords=["SDE"], platforms=["naukri"])
            connection = PlatformConnection(user_id=user.id, platform="naukri", status="connecting")
            job = JobMatch(
                user_id=user.id,
                platform="naukri",
                title="SDE",
                company="Example",
                source_url="https://example.test/job",
                url_hash="b" * 64,
                apply_mode="auto",
                recommendation_state="recommended",
                automation_ready=True,
                review_status="applying",
            )
            db.add_all([resume, run, connection, job])
            db.flush()
            batch = ApplicationBatch(user_id=user.id, resume_id=resume.id, status="running", total_count=1)
            db.add(batch)
            db.flush()
            item = ApplicationBatchItem(batch_id=batch.id, job_match_id=job.id, status="running")
            db.add(item)
            db.add_all(
                [
                    AutomationTask(user_id=user.id, task_type="apply_batch", status="running", payload={"user_id": user.id, "batch_id": batch.id}),
                    AutomationTask(user_id=user.id, task_type="search_jobs", status="running", payload={"user_id": user.id, "search_run_id": run.id}),
                    AutomationTask(user_id=user.id, task_type="connect_platform", status="running", payload={"user_id": user.id, "platform": "naukri"}),
                ]
            )
            db.flush()
            ids = (batch.id, item.id, run.id, connection.id, job.id)

        with patch("local_api.recovery.SessionLocal", sessions):
            counts = reconcile_interrupted_work()

        with sessions() as db:
            batch = db.get(ApplicationBatch, ids[0])
            item = db.get(ApplicationBatchItem, ids[1])
            run = db.get(SearchRun, ids[2])
            connection = db.get(PlatformConnection, ids[3])
            job = db.get(JobMatch, ids[4])
            self.assertEqual(counts, {"tasks": 3, "batches": 1, "searches": 1, "connections": 1})
            self.assertEqual(batch.status, "needs_attention")
            self.assertEqual(item.status, "needs_attention")
            self.assertEqual(job.review_status, "needs_attention")
            self.assertEqual(run.status, "failed")
            self.assertEqual(connection.status, "needs_attention")
            self.assertEqual(
                set(db.scalars(select(AutomationTask.status)).all()),
                {"failed"},
            )


if __name__ == "__main__":
    unittest.main()
