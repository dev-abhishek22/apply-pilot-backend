from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from automation.application_preview import ApplicationPreview
from local_api.database import Base
from local_api.models import ApplicationBatch, ApplicationBatchItem, ApplicationEvent, JobMatch, Resume, SearchRun, User
from local_api.routers.workflow import application_batch_activity, application_batch_preview, bulk_job_status, job_tab_counts, legacy_applications, list_batches, list_jobs, list_searches, patch_job
from local_api.schemas import ApplicationBatchActivityRead, JobBulkStatusUpdate, JobUpdate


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
                    q=None,
                    page=1,
                    page_size=25,
                    limit=100,
                    user=self.user,
                    db=self.db,
                )
            self.assertTrue(rows["items"][0].automation_ready)
            self.assertEqual(rows["items"][0].match_explanation["blockers"], [])

            batch = ApplicationBatch(user_id=self.user.id, resume_id=resume.id, status="completed", total_count=1, completed_count=1, successful_count=1)
            self.db.add(batch)
            self.db.flush()
            self.db.add(ApplicationBatchItem(batch_id=batch.id, job_match_id=job.id, status="confirmed"))
            self.db.commit()
            history = legacy_applications(
                page=1,
                page_size=25,
                limit=100,
                status=None,
                user=self.user,
                db=self.db,
            )
            self.assertEqual(history["items"][0]["status"], "applied")

    def test_jobs_paginate_after_server_side_text_filter(self):
        for index in range(7):
            self.db.add(
                JobMatch(
                    user_id=self.user.id,
                    platform="naukri",
                    title=(
                        f"Backend Engineer {index}"
                        if index < 5
                        else f"Frontend Engineer {index}"
                    ),
                    company="Example",
                    location="Gurugram",
                    description="Python services",
                    source_url=f"https://example.test/jobs/{index}",
                    url_hash=f"{index:064x}",
                    apply_mode="external",
                    match_score=index / 10,
                    recommendation_state="manual_required",
                    automation_ready=False,
                    review_status="new",
                )
            )
        self.db.commit()

        with patch("local_api.routers.workflow.has_state", return_value=True):
            jobs = list_jobs(
                recommendation=None,
                review_status=None,
                platform=None,
                min_score=0,
                q="backend",
                page=2,
                page_size=2,
                limit=None,
                user=self.user,
                db=self.db,
            )

        self.assertEqual(jobs["total"], 5)
        self.assertEqual(jobs["page"], 2)
        self.assertEqual(jobs["page_size"], 2)
        self.assertEqual(jobs["pages"], 3)
        self.assertEqual(len(jobs["items"]), 2)
        self.assertTrue(
            all("Backend" in row.title for row in jobs["items"])
        )

    def test_job_tab_counts_match_recommendation_and_workflow_views(self):
        fixtures = [
            ("recommended", "applied"),
            ("recommended", "manual_applied"),
            ("recommended", "queued"),
            ("needs_review", "needs_attention"),
            ("manual_required", "saved"),
            ("manual_required", "failed"),
        ]
        for index, (recommendation, status) in enumerate(fixtures):
            self.db.add(
                JobMatch(
                    user_id=self.user.id,
                    platform="hirist",
                    title=f"Job {index}",
                    company="Example",
                    source_url=f"https://example.test/counts/{index}",
                    url_hash=f"c{index:063x}",
                    apply_mode="auto",
                    match_score=0.8,
                    recommendation_state=recommendation,
                    automation_ready=True,
                    review_status=status,
                )
            )
        self.db.commit()

        counts = job_tab_counts(user=self.user, db=self.db)

        self.assertEqual(
            counts,
            {
                "all": 6,
                "recommended": 1,
                "review": 1,
                "manual": 2,
                "saved": 1,
                "queued": 1,
                "applying": 0,
                "attention": 1,
                "applied": 2,
                "failed": 1,
                "dismissed": 0,
            },
        )

        recommended = list_jobs(
            recommendation="recommended",
            review_status=None,
            platform=None,
            min_score=0,
            q=None,
            page=1,
            page_size=25,
            limit=None,
            user=self.user,
            db=self.db,
        )
        self.assertEqual(recommended["total"], 1)
        self.assertEqual(recommended["items"][0].review_status, "queued")

    def test_bulk_dismiss_and_restore_move_jobs_between_views(self):
        jobs = []
        for index in range(2):
            job = JobMatch(
                user_id=self.user.id,
                platform="naukri",
                title=f"Dismiss me {index}",
                company="Example",
                source_url=f"https://example.test/dismiss/{index}",
                url_hash=f"d{index:063x}",
                apply_mode="auto",
                match_score=0.9,
                recommendation_state="recommended",
                automation_ready=True,
                review_status="new",
                user_override=index == 0,
            )
            self.db.add(job)
            jobs.append(job)
        self.db.commit()

        result = bulk_job_status(
            JobBulkStatusUpdate(job_ids=[job.id for job in jobs], action="dismiss"),
            user=self.user,
            db=self.db,
        )
        self.assertEqual(result, {"updated_count": 2, "review_status": "dismissed"})
        self.assertTrue(all(not job.user_override for job in jobs))
        self.assertEqual(job_tab_counts(user=self.user, db=self.db)["dismissed"], 2)

        recommended = list_jobs(
            recommendation="recommended", review_status=None, platform=None,
            min_score=0, q=None, page=1, page_size=25, limit=None,
            user=self.user, db=self.db,
        )
        dismissed = list_jobs(
            recommendation=None, review_status="dismissed", platform=None,
            min_score=0, q=None, page=1, page_size=25, limit=None,
            user=self.user, db=self.db,
        )
        self.assertEqual(recommended["total"], 0)
        self.assertEqual(dismissed["total"], 2)

        repeat = bulk_job_status(
            JobBulkStatusUpdate(job_ids=[job.id for job in jobs], action="dismiss"),
            user=self.user,
            db=self.db,
        )
        self.assertEqual(repeat["updated_count"], 0)

        restored = bulk_job_status(
            JobBulkStatusUpdate(job_ids=[jobs[0].id], action="restore"),
            user=self.user,
            db=self.db,
        )
        self.assertEqual(restored, {"updated_count": 1, "review_status": "new"})
        self.db.refresh(jobs[0])
        self.assertEqual(jobs[0].recommendation_state, "recommended")
        self.assertEqual(jobs[0].review_status, "new")
        self.assertIsNone(jobs[0].user_decision)

    def test_bulk_status_is_user_scoped_and_never_partially_mutates(self):
        other = User(email="other@example.test", password_hash="x", display_name="Other")
        self.db.add(other)
        self.db.flush()
        owned = JobMatch(
            user_id=self.user.id, platform="naukri", title="Owned", company="Example",
            source_url="https://example.test/owned", url_hash="e" * 64,
            apply_mode="auto", recommendation_state="recommended", review_status="new",
        )
        foreign = JobMatch(
            user_id=other.id, platform="naukri", title="Foreign", company="Example",
            source_url="https://example.test/foreign", url_hash="f" * 64,
            apply_mode="auto", recommendation_state="recommended", review_status="new",
        )
        self.db.add_all([owned, foreign])
        self.db.commit()

        with self.assertRaises(HTTPException) as captured:
            bulk_job_status(
                JobBulkStatusUpdate(job_ids=[owned.id, foreign.id], action="dismiss"),
                user=self.user,
                db=self.db,
            )
        self.assertEqual(captured.exception.status_code, 404)
        self.db.refresh(owned)
        self.assertEqual(owned.review_status, "new")
        self.assertIsNone(owned.user_decision)

    def test_bulk_dismiss_rejects_stale_status_with_confirmed_application_atomically(self):
        resume = Resume(
            user_id=self.user.id,
            original_filename="confirmed.pdf",
            storage_path="/tmp/confirmed.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            checksum_sha256="7" * 64,
            parse_status="parsed",
            is_active=True,
        )
        confirmed = JobMatch(
            user_id=self.user.id, platform="naukri", title="Confirmed", company="Example",
            source_url="https://example.test/confirmed-stale", url_hash="6" * 64,
            apply_mode="auto", recommendation_state="recommended", review_status="failed",
        )
        ordinary = JobMatch(
            user_id=self.user.id, platform="naukri", title="Ordinary", company="Example",
            source_url="https://example.test/ordinary", url_hash="5" * 64,
            apply_mode="auto", recommendation_state="recommended", review_status="new",
        )
        self.db.add_all([resume, confirmed, ordinary])
        self.db.flush()
        batch = ApplicationBatch(
            user_id=self.user.id,
            resume_id=resume.id,
            status="completed",
            total_count=1,
            completed_count=1,
            successful_count=1,
        )
        self.db.add(batch)
        self.db.flush()
        self.db.add(
            ApplicationBatchItem(
                batch_id=batch.id,
                job_match_id=confirmed.id,
                status="confirmed",
            )
        )
        self.db.commit()

        with self.assertRaises(HTTPException) as captured:
            bulk_job_status(
                JobBulkStatusUpdate(
                    job_ids=[ordinary.id, confirmed.id],
                    action="dismiss",
                ),
                user=self.user,
                db=self.db,
            )
        self.assertEqual(captured.exception.status_code, 409)
        self.db.refresh(confirmed)
        self.db.refresh(ordinary)
        self.assertEqual(confirmed.review_status, "failed")
        self.assertIsNone(confirmed.user_decision)
        self.assertEqual(ordinary.review_status, "new")
        self.assertIsNone(ordinary.user_decision)

    def test_single_job_dismiss_uses_the_same_guards_and_normalization(self):
        job = JobMatch(
            user_id=self.user.id, platform="naukri", title="Single", company="Example",
            source_url="https://example.test/single-dismiss", url_hash="9" * 64,
            apply_mode="auto", recommendation_state="recommended", review_status="queued",
            user_override=True,
        )
        self.db.add(job)
        self.db.commit()

        with self.assertRaises(HTTPException) as captured:
            patch_job(
                job.id,
                JobUpdate(user_decision="dismiss", review_status="dismissed"),
                user=self.user,
                db=self.db,
            )
        self.assertEqual(captured.exception.status_code, 409)
        self.db.refresh(job)
        self.assertEqual(job.review_status, "queued")
        self.assertTrue(job.user_override)

        job.review_status = "new"
        self.db.commit()
        dismissed = patch_job(
            job.id,
            JobUpdate(user_decision="save", review_status="dismissed"),
            user=self.user,
            db=self.db,
        )
        self.assertEqual(dismissed.review_status, "dismissed")
        self.assertEqual(dismissed.user_decision, "dismiss")
        self.assertFalse(dismissed.user_override)

        restored = patch_job(
            job.id,
            JobUpdate(user_decision="clear"),
            user=self.user,
            db=self.db,
        )
        self.assertEqual(restored.review_status, "new")
        self.assertIsNone(restored.user_decision)
        self.assertFalse(restored.user_override)

    def test_search_runs_support_active_filter_and_pagination(self):
        statuses = ["finished", "queued", "running", "failed", "queued"]
        for index, status in enumerate(statuses):
            self.db.add(
                SearchRun(
                    user_id=self.user.id,
                    status=status,
                    keywords=[f"role-{index}"],
                    platforms=["naukri"],
                    location="India",
                )
            )
        self.db.commit()

        active = list_searches(
            page=2,
            page_size=2,
            limit=None,
            status=None,
            active=True,
            user=self.user,
            db=self.db,
        )
        self.assertEqual(active["total"], 3)
        self.assertEqual(active["pages"], 2)
        self.assertEqual(len(active["items"]), 1)
        self.assertTrue(
            all(row.status in {"queued", "running"} for row in active["items"])
        )

    def test_batch_and_history_pages_include_global_totals(self):
        resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path="/tmp/resume.pdf",
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="c" * 64,
            parse_status="parsed",
            is_active=True,
        )
        self.db.add(resume)
        self.db.flush()
        statuses = ["completed", "running", "completed", "failed", "queued"]
        for index, status in enumerate(statuses):
            job = JobMatch(
                user_id=self.user.id,
                platform="naukri",
                title=f"Job {index}",
                company="Example",
                source_url=f"https://example.test/history/{index}",
                url_hash=f"{index + 20:064x}",
                apply_mode="auto",
                recommendation_state="recommended",
                automation_ready=True,
                review_status="applied",
            )
            self.db.add(job)
            self.db.flush()
            batch = ApplicationBatch(
                user_id=self.user.id,
                resume_id=resume.id,
                status=status,
                total_count=2,
                completed_count=1,
                successful_count=1,
                attention_count=1 if index == 2 else 0,
                failed_count=1 if index == 3 else 0,
            )
            self.db.add(batch)
            self.db.flush()
            self.db.add(
                ApplicationBatchItem(
                    batch_id=batch.id,
                    job_match_id=job.id,
                    status="confirmed" if index < 3 else "failed",
                )
            )
        self.db.commit()

        batches = list_batches(
            page=2,
            page_size=2,
            limit=None,
            user=self.user,
            db=self.db,
        )
        self.assertEqual(batches["total"], 5)
        self.assertEqual(batches["pages"], 3)
        self.assertEqual(len(batches["items"]), 2)
        self.assertEqual(batches["summary"]["total_count"], 10)
        self.assertEqual(batches["summary"]["successful_count"], 5)
        self.assertEqual(batches["summary"]["attention_count"], 1)
        self.assertEqual(batches["summary"]["failed_count"], 1)
        self.assertEqual(batches["summary"]["active_count"], 2)
        self.assertEqual(batches["summary"]["remaining_count"], 5)

        applied = legacy_applications(
            page=2,
            page_size=2,
            limit=None,
            status="applied",
            user=self.user,
            db=self.db,
        )
        self.assertEqual(applied["total"], 3)
        self.assertEqual(applied["pages"], 2)
        self.assertEqual(len(applied["items"]), 1)
        self.assertTrue(
            all(row["status"] == "applied" for row in applied["items"])
        )

    def test_application_activity_returns_current_job_and_queue_depth(self):
        resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path="/tmp/resume.pdf",
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="d" * 64,
            parse_status="parsed",
            is_active=True,
        )
        job = JobMatch(
            user_id=self.user.id,
            platform="hirist",
            title="Python Backend Engineer",
            company="Example",
            location="Gurugram",
            source_url="https://example.test/jobs/live",
            url_hash="e" * 64,
            apply_mode="auto",
            recommendation_state="recommended",
            automation_ready=True,
            review_status="applying",
        )
        self.db.add_all([resume, job])
        self.db.flush()
        running = ApplicationBatch(
            user_id=self.user.id,
            resume_id=resume.id,
            status="running",
            headless=True,
            total_count=3,
            completed_count=1,
            successful_count=1,
        )
        queued = ApplicationBatch(
            user_id=self.user.id,
            resume_id=resume.id,
            status="queued",
            total_count=1,
        )
        self.db.add_all([running, queued])
        self.db.flush()
        item = ApplicationBatchItem(
            batch_id=running.id,
            job_match_id=job.id,
            status="running",
        )
        self.db.add(item)
        self.db.flush()
        event = ApplicationEvent(
            batch_item_id=item.id,
            status="applying",
            message="Applying now",
            event_data={
                "platform": "hirist",
                "title": "Python Backend Engineer",
                "company": "Example",
                "location": "Gurugram",
                "apply_url": "https://example.test/jobs/live",
                "position": 2,
                "total": 3,
            },
        )
        self.db.add(event)
        other = User(
            email="other@example.test",
            password_hash="x",
            display_name="Other",
        )
        self.db.add(other)
        self.db.flush()
        other_resume = Resume(
            user_id=other.id,
            original_filename="other.pdf",
            storage_path="/tmp/other.pdf",
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="f" * 64,
            parse_status="parsed",
            is_active=True,
        )
        self.db.add(other_resume)
        self.db.flush()
        self.db.add(
            ApplicationBatch(
                user_id=other.id,
                resume_id=other_resume.id,
                status="queued",
                total_count=10,
            )
        )
        self.db.commit()

        activity = application_batch_activity(user=self.user, db=self.db)
        validated = ApplicationBatchActivityRead.model_validate(activity)

        self.assertEqual(activity["batch"]["id"], running.id)
        self.assertEqual(activity["batch"]["pending_count"], 2)
        self.assertEqual(activity["queued_batch_count"], 1)
        self.assertEqual(activity["current"]["event_id"], event.id)
        self.assertEqual(activity["current"]["job_id"], job.id)
        self.assertEqual(activity["current"]["platform"], "hirist")
        self.assertEqual(activity["current"]["position"], 2)
        self.assertEqual(activity["current"]["total"], 3)
        self.assertEqual(validated.queued_batch_count, 1)

    def test_application_preview_is_owner_scoped_and_not_cached(self):
        resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path="/tmp/resume.pdf",
            mime_type="application/pdf",
            size_bytes=9,
            checksum_sha256="1" * 64,
            parse_status="parsed",
            is_active=True,
        )
        self.db.add(resume)
        self.db.flush()
        batch = ApplicationBatch(
            user_id=self.user.id,
            resume_id=resume.id,
            status="running",
            total_count=1,
        )
        other = User(
            email="preview-other@example.test",
            password_hash="x",
            display_name="Other",
        )
        self.db.add_all([batch, other])
        self.db.commit()

        with patch(
            "local_api.routers.workflow.read_application_preview",
            return_value=None,
        ):
            empty = application_batch_preview(
                batch.id,
                user=self.user,
                db=self.db,
            )
        self.assertEqual(empty.status_code, 204)
        self.assertIn("no-store", empty.headers["cache-control"])

        frame = ApplicationPreview(
            content=b"jpeg-frame",
            updated_at_ns=1_764_220_800_000_000_000,
        )
        with patch(
            "local_api.routers.workflow.read_application_preview",
            return_value=frame,
        ):
            response = application_batch_preview(
                batch.id,
                user=self.user,
                db=self.db,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, b"jpeg-frame")
        self.assertEqual(response.media_type, "image/jpeg")
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertIn("T", response.headers["x-preview-captured-at"])

        with self.assertRaises(HTTPException) as denied:
            application_batch_preview(
                batch.id,
                user=other,
                db=self.db,
            )
        self.assertEqual(denied.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
