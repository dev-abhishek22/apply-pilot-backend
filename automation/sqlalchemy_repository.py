"""Concrete SQLAlchemy persistence for the local FastAPI application."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select

from automation.pipeline import canonical_job_url
from automation.queue import TaskEnvelope
from local_api.database import SessionLocal
from local_api.form_answers import prepare_form_answer_records
from local_api.models import (
    ApplicationBatch,
    ApplicationBatchItem,
    ApplicationEvent,
    ApplicationFormAnswer,
    AutomationTask,
    JobMatch,
    SearchRun,
    utc_now,
)


def _number(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _safe_web_url(value: Any) -> str | None:
    raw = str(value or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return raw


def _task_envelope(task: AutomationTask) -> TaskEnvelope:
    return TaskEnvelope(
        id=task.id,
        task_type=task.task_type,
        payload=dict(task.payload or {}),
        attempts=task.attempts,
        max_attempts=task.max_attempts,
        status=task.status,
        created_at=task.created_at,
    )


class SQLAlchemyTaskRepository:
    """Durable task store using atomic MySQL row claims."""

    async def create_task(
        self, task_type: str, payload: dict[str, Any], max_attempts: int
    ) -> TaskEnvelope:
        return await asyncio.to_thread(
            self._create_task, task_type, payload, max_attempts
        )

    @staticmethod
    def _create_task(task_type, payload, max_attempts):
        user_id = int(payload.get("user_id") or 0)
        if user_id <= 0:
            raise ValueError("Automation task payload requires user_id")
        with SessionLocal.begin() as db:
            task = AutomationTask(
                user_id=user_id,
                task_type=task_type,
                status="queued",
                payload=dict(payload),
                attempts=0,
                max_attempts=max(1, int(max_attempts)),
                available_at=utc_now(),
            )
            db.add(task)
            db.flush()
            envelope = _task_envelope(task)
        return envelope

    async def claim_next_task(self) -> TaskEnvelope | None:
        return await asyncio.to_thread(self._claim_next_task)

    @staticmethod
    def _claim_next_task():
        with SessionLocal.begin() as db:
            task = db.scalar(
                select(AutomationTask)
                .where(
                    AutomationTask.status == "queued",
                    AutomationTask.available_at <= utc_now(),
                )
                .order_by(AutomationTask.available_at, AutomationTask.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if task is None:
                return None
            task.status = "running"
            task.attempts += 1
            task.locked_at = utc_now()
            task.started_at = task.started_at or utc_now()
            db.flush()
            return _task_envelope(task)

    async def claim_task(self, task_id: int | str) -> TaskEnvelope | None:
        return await asyncio.to_thread(self._claim_task, int(task_id))

    @staticmethod
    def _claim_task(task_id: int):
        with SessionLocal.begin() as db:
            task = db.scalar(
                select(AutomationTask)
                .where(
                    AutomationTask.id == task_id,
                    AutomationTask.status == "queued",
                    AutomationTask.available_at <= utc_now(),
                )
                .with_for_update()
            )
            if task is None:
                return None
            task.status = "running"
            task.attempts += 1
            task.locked_at = utc_now()
            task.started_at = task.started_at or utc_now()
            db.flush()
            return _task_envelope(task)

    async def complete_task(
        self, task_id: int | str, result: dict[str, Any]
    ) -> None:
        await asyncio.to_thread(self._complete_task, int(task_id), result)

    @staticmethod
    def _complete_task(task_id, result):
        with SessionLocal.begin() as db:
            task = db.get(AutomationTask, task_id)
            if task is None or task.status == "cancelled":
                return
            task.status = "completed"
            task.result = dict(result)
            task.error = None
            task.locked_at = None
            task.finished_at = utc_now()

    async def fail_task(
        self, task_id: int | str, error: str, *, retry: bool
    ) -> None:
        await asyncio.to_thread(self._fail_task, int(task_id), error, retry)

    @staticmethod
    def _fail_task(task_id, error, retry):
        with SessionLocal.begin() as db:
            task = db.get(AutomationTask, task_id)
            if task is None or task.status == "cancelled":
                return
            task.error = str(error)[:10000]
            task.locked_at = None
            if retry and task.attempts < task.max_attempts:
                task.status = "queued"
                task.available_at = utc_now()
            else:
                task.status = "failed"
                task.finished_at = utc_now()

    async def cancel_task(self, task_id: int | str) -> bool:
        return await asyncio.to_thread(self._cancel_task, int(task_id))

    @staticmethod
    def _cancel_task(task_id):
        with SessionLocal.begin() as db:
            task = db.get(AutomationTask, task_id)
            if task is None or task.status not in {"queued", "running"}:
                return False
            task.status = "cancelled"
            task.finished_at = utc_now()
            task.locked_at = None
            return True


class SQLAlchemySearchPersistence:
    def __init__(self, user_id: int):
        self.user_id = int(user_id)

    async def search_started(self, search_run_id: int | str) -> None:
        await asyncio.to_thread(self._search_started, int(search_run_id))

    def _search_started(self, run_id):
        with SessionLocal.begin() as db:
            run = db.get(SearchRun, run_id)
            if run and run.user_id == self.user_id:
                run.status = "running"
                run.started_at = utc_now()
                run.error = None

    async def platform_finished(
        self,
        search_run_id: int | str,
        platform: str,
        *,
        discovered_count: int,
        error: str | None = None,
    ) -> None:
        if error:
            await asyncio.to_thread(
                self._append_search_error,
                int(search_run_id),
                f"{platform}: {error}",
            )

    def _append_search_error(self, run_id, message):
        with SessionLocal.begin() as db:
            run = db.get(SearchRun, run_id)
            if run and run.user_id == self.user_id:
                existing = (run.error or "").strip()
                run.error = f"{existing}\n{message}".strip()[:10000]

    async def save_discovered_jobs(
        self, search_run_id: int | str, jobs: list[dict[str, Any]]
    ) -> int:
        return await asyncio.to_thread(
            self._save_discovered_jobs, int(search_run_id), jobs
        )

    def _save_discovered_jobs(self, run_id, jobs):
        accepted = 0
        now = utc_now()
        with SessionLocal.begin() as db:
            run = db.get(SearchRun, run_id)
            if run is None or run.user_id != self.user_id:
                raise ValueError("Search run not found for user")
            for raw in jobs:
                source_url = _safe_web_url(
                    raw.get("apply_url") or raw.get("source_url")
                )
                if not source_url:
                    identity = "|".join(
                        str(raw.get(key) or "")
                        for key in ("platform", "title", "company")
                    )
                    normalized = "missing://" + hashlib.sha256(
                        identity.encode("utf-8")
                    ).hexdigest()
                    source_url = ""
                else:
                    normalized = canonical_job_url(source_url)
                url_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                match = db.scalar(
                    select(JobMatch).where(
                        JobMatch.user_id == self.user_id,
                        JobMatch.url_hash == url_hash,
                    )
                )
                is_new = match is None
                if match is None:
                    match = JobMatch(
                        user_id=self.user_id,
                        url_hash=url_hash,
                        source_url=source_url,
                        platform=str(raw.get("platform") or "unknown")[:64],
                        title=str(raw.get("title") or "Unknown")[:512],
                        company=str(raw.get("company") or "Unknown")[:512],
                        recommendation_state="needs_review",
                        review_status="new",
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                    db.add(match)
                match.search_run_id = run_id
                match.platform = str(raw.get("platform") or "unknown")[:64]
                match.title = str(raw.get("title") or "Unknown")[:512]
                match.company = str(raw.get("company") or "Unknown")[:512]
                match.location = str(raw.get("location") or "")[:512] or None
                match.salary = str(raw.get("salary") or "")[:255] or None
                match.description = raw.get("description") or None
                match.source_url = source_url
                match.external_apply_url = _safe_web_url(
                    raw.get("external_apply_url")
                )
                match.apply_mode = str(raw.get("apply_mode") or "unknown")[:32]
                match.match_score = _number(raw.get("match_score")) or Decimal("0")
                match.experience_min = _number(raw.get("experience_min"))
                match.experience_max = _number(raw.get("experience_max"))
                match.posted_days_ago = raw.get("posted_days_ago")
                recommendation = str(
                    raw.get("recommendation_state") or "needs_review"
                )
                # A previous explicit Apply Anyway decision remains in force
                # after a rescore, while safety blockers still set readiness.
                if match.user_override and recommendation == "needs_review":
                    recommendation = "recommended"
                match.recommendation_state = recommendation[:32]
                match.automation_ready = bool(raw.get("automation_ready"))
                match.warning_reasons = list(raw.get("warnings") or ())
                match.match_explanation = {
                    "warnings": list(raw.get("warnings") or ()),
                    "blockers": list(raw.get("blockers") or ()),
                    "matched_skills": list(raw.get("matched_skills") or ()),
                    "missing_skills": list(raw.get("missing_skills") or ()),
                }
                if is_new and recommendation == "manual_required":
                    match.review_status = "manual_required"
                match.last_seen_at = now
                accepted += 1
        return accepted

    async def search_finished(
        self,
        search_run_id: int | str,
        *,
        discovered_count: int,
        saved_count: int,
        error: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            self._search_finished,
            int(search_run_id),
            discovered_count,
            error,
        )

    def _search_finished(self, run_id, discovered_count, error):
        with SessionLocal.begin() as db:
            run = db.get(SearchRun, run_id)
            if run is None or run.user_id != self.user_id:
                return
            run.discovered_count = int(discovered_count)
            run.recommended_count = int(
                db.scalar(
                    select(func.count(JobMatch.id)).where(
                        JobMatch.search_run_id == run_id,
                        JobMatch.user_id == self.user_id,
                        JobMatch.recommendation_state == "recommended",
                    )
                )
                or 0
            )
            if error:
                run.status = "failed"
                run.error = str(error)[:10000]
            else:
                run.status = "partial" if run.error else "completed"
            run.finished_at = utc_now()


class SQLAlchemyApplicationPersistence:
    def __init__(self, user_id: int):
        self.user_id = int(user_id)

    async def batch_started(self, batch_id: int | str) -> None:
        await asyncio.to_thread(self._batch_started, int(batch_id))

    def _batch_started(self, batch_id):
        with SessionLocal.begin() as db:
            batch = db.get(ApplicationBatch, batch_id)
            if batch and batch.user_id == self.user_id:
                now = utc_now()
                batch.status = "running"
                batch.started_at = now
                rows = db.scalars(
                    select(ApplicationBatchItem).where(
                        ApplicationBatchItem.batch_id == batch_id
                    )
                ).all()
                for item in rows:
                    if item.status == "queued":
                        item.status = "running"
                        item.started_at = item.started_at or now
                        match = db.get(JobMatch, item.job_match_id)
                        if match and match.user_id == self.user_id:
                            match.review_status = "applying"

    async def item_started(
        self, batch_id: int | str, event: dict[str, Any]
    ) -> None:
        await asyncio.to_thread(
            self._item_started, int(batch_id), dict(event)
        )

    def _item_started(self, batch_id: int, event: dict[str, Any]) -> None:
        job_id = event.get("job_match_id") or event.get("id")
        source_url = str(
            event.get("apply_url") or event.get("source_url") or ""
        ).strip()
        with SessionLocal.begin() as db:
            batch = db.get(ApplicationBatch, batch_id)
            if batch is None or batch.user_id != self.user_id:
                return
            match = db.get(JobMatch, int(job_id)) if job_id else None
            if match is None and source_url:
                normalized = canonical_job_url(source_url)
                url_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                match = db.scalar(
                    select(JobMatch).where(
                        JobMatch.user_id == self.user_id,
                        JobMatch.url_hash == url_hash,
                    )
                )
            if match is None or match.user_id != self.user_id:
                return
            item = db.scalar(
                select(ApplicationBatchItem).where(
                    ApplicationBatchItem.batch_id == batch_id,
                    ApplicationBatchItem.job_match_id == match.id,
                )
            )
            if item is None:
                return
            now = utc_now()
            batch.status = "running"
            batch.started_at = batch.started_at or now
            item.status = "running"
            item.started_at = item.started_at or now
            match.review_status = "applying"
            position = max(1, int(event.get("position") or 1))
            total = max(position, int(event.get("total") or batch.total_count or 1))
            db.add(
                ApplicationEvent(
                    batch_item_id=item.id,
                    status="applying",
                    message=f"Applying to {match.title} at {match.company}",
                    event_data={
                        "job_match_id": match.id,
                        "platform": str(event.get("platform") or match.platform),
                        "title": str(event.get("title") or match.title),
                        "company": str(event.get("company") or match.company),
                        "location": event.get("location") or match.location,
                        "apply_url": source_url or match.source_url,
                        "position": position,
                        "total": total,
                    },
                )
            )

    async def record_outcome(
        self, batch_id: int | str, outcome: dict[str, Any]
    ) -> None:
        await asyncio.to_thread(
            self._record_outcome, int(batch_id), dict(outcome)
        )

    def _record_outcome(self, batch_id, outcome):
        job_id = outcome.get("job_match_id") or outcome.get("id")
        source_url = str(
            outcome.get("apply_url") or outcome.get("source_url") or ""
        )
        with SessionLocal.begin() as db:
            batch = db.get(ApplicationBatch, batch_id)
            if batch is None or batch.user_id != self.user_id:
                return
            match = db.get(JobMatch, int(job_id)) if job_id else None
            if match is None and source_url:
                normalized = canonical_job_url(source_url)
                url_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                match = db.scalar(
                    select(JobMatch).where(
                        JobMatch.user_id == self.user_id,
                        JobMatch.url_hash == url_hash,
                    )
                )
            if match is None:
                return
            item = db.scalar(
                select(ApplicationBatchItem).where(
                    ApplicationBatchItem.batch_id == batch_id,
                    ApplicationBatchItem.job_match_id == match.id,
                )
            )
            if item is None:
                return
            status = str(outcome.get("outcome_status") or "failed")
            item.status = status[:32]
            item.attempt_count += 1
            item.started_at = item.started_at or batch.started_at or utc_now()
            item.confirmation = outcome.get("confirmation") or None
            item.error = outcome.get("attention_reason") or outcome.get("error") or None
            item.finished_at = utc_now()
            external_url = str(
                outcome.get("external_url")
                or outcome.get("external_apply_url")
                or ""
            ).strip()
            for answer in prepare_form_answer_records(outcome.get("qa_log")):
                db.add(
                    ApplicationFormAnswer(
                        user_id=self.user_id,
                        batch_id=batch.id,
                        batch_item_id=item.id,
                        job_match_id=match.id,
                        platform=str(
                            outcome.get("platform") or match.platform or "unknown"
                        )[:64],
                        application_outcome=status[:32],
                        attempt_number=item.attempt_count,
                        **answer,
                    )
                )
            if status == "manual_required":
                if external_url:
                    match.external_apply_url = external_url
                match.apply_mode = "external"
                match.recommendation_state = "manual_required"
                match.automation_ready = False
                warnings = list(match.warning_reasons or [])
                if "external_application" not in warnings:
                    warnings.append("external_application")
                match.warning_reasons = warnings
                explanation = dict(match.match_explanation or {})
                blockers = list(explanation.get("blockers") or [])
                if "external_application" not in blockers:
                    blockers.append("external_application")
                explanation["blockers"] = blockers
                explanation["external_apply_url"] = external_url or None
                match.match_explanation = explanation
            db.add(
                ApplicationEvent(
                    batch_item_id=item.id,
                    status=status[:32],
                    message=item.confirmation or item.error,
                    event_data={
                        "platform": outcome.get("platform"),
                        "apply_url": source_url,
                        "external_apply_url": external_url or None,
                        "synthetic_outcome": bool(
                            outcome.get("synthetic_outcome", False)
                        ),
                    },
                )
            )
            if status == "skipped":
                reason = str(item.error or "").casefold()
                match.review_status = (
                    "applied" if "already applied" in reason else "saved"
                )
            else:
                match.review_status = {
                    "confirmed": "applied",
                    "manual_required": "manual_required",
                    "needs_attention": "needs_attention",
                    "failed": "failed",
                }.get(status, match.review_status)

    async def batch_finished(
        self, batch_id: int | str, summary: dict[str, Any]
    ) -> None:
        await asyncio.to_thread(self._batch_finished, int(batch_id), summary)

    def _batch_finished(self, batch_id, summary):
        with SessionLocal.begin() as db:
            batch = db.get(ApplicationBatch, batch_id)
            if batch is None or batch.user_id != self.user_id:
                return
            rows = db.scalars(
                select(ApplicationBatchItem).where(
                    ApplicationBatchItem.batch_id == batch_id
                )
            ).all()
            now = utc_now()
            for row in rows:
                if row.status not in {"queued", "running"}:
                    continue
                row.status = "failed"
                row.error = "Application worker finished without a terminal result"
                row.finished_at = now
                db.add(
                    ApplicationEvent(
                        batch_item_id=row.id,
                        status="failed",
                        message=row.error,
                        event_data={"synthetic_outcome": True},
                    )
                )
                match = db.get(JobMatch, row.job_match_id)
                if match and match.user_id == self.user_id:
                    match.review_status = "failed"
            batch.completed_count = len(
                [row for row in rows if row.status not in {"queued", "running"}]
            )
            batch.successful_count = len(
                [row for row in rows if row.status == "confirmed"]
            )
            batch.attention_count = len(
                [row for row in rows if row.status in {"needs_attention", "manual_required"}]
            )
            batch.failed_count = len(
                [row for row in rows if row.status == "failed"]
            )
            batch.status = (
                "completed_with_attention"
                if batch.attention_count or batch.failed_count
                else "completed"
            )
            batch.finished_at = utc_now()

    async def batch_failed(self, batch_id: int | str, error: str) -> None:
        await asyncio.to_thread(self._batch_failed, int(batch_id), str(error))

    def _batch_failed(self, batch_id: int, error: str) -> None:
        message = (error or "Application batch failed")[:10000]
        with SessionLocal.begin() as db:
            batch = db.get(ApplicationBatch, batch_id)
            if batch is None or batch.user_id != self.user_id:
                return
            now = utc_now()
            rows = db.scalars(
                select(ApplicationBatchItem).where(
                    ApplicationBatchItem.batch_id == batch_id
                )
            ).all()
            for row in rows:
                if row.status in {"queued", "running"}:
                    # The browser may have submitted immediately before the
                    # process failed. Never turn an unknown final state into a
                    # definite failure (or retry it automatically).
                    row.status = "needs_attention"
                    row.error = message
                    row.finished_at = now
                    db.add(
                        ApplicationEvent(
                            batch_item_id=row.id,
                            status="needs_attention",
                            message=message,
                            event_data={"batch_failure": True, "outcome_uncertain": True},
                        )
                    )
                    match = db.get(JobMatch, row.job_match_id)
                    if match and match.user_id == self.user_id:
                        match.review_status = "needs_attention"
            batch.completed_count = len(
                [row for row in rows if row.status not in {"queued", "running"}]
            )
            batch.successful_count = len(
                [row for row in rows if row.status == "confirmed"]
            )
            batch.attention_count = len(
                [
                    row
                    for row in rows
                    if row.status in {"needs_attention", "manual_required"}
                ]
            )
            batch.failed_count = len(
                [row for row in rows if row.status == "failed"]
            )
            batch.status = "needs_attention"
            batch.finished_at = now
