"""Recover durable workflow state left behind by an interrupted local worker."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import (
    ApplicationBatch,
    ApplicationBatchItem,
    AutomationTask,
    JobMatch,
    PlatformConnection,
    SearchRun,
    utc_now,
)


INTERRUPTED_MESSAGE = (
    "The local worker stopped before this operation reached a confirmed final "
    "state. Review it before retrying."
)


def _finish_batch_as_attention(
    db: Session, batch: ApplicationBatch, message: str = INTERRUPTED_MESSAGE
) -> None:
    rows = db.scalars(
        select(ApplicationBatchItem).where(
            ApplicationBatchItem.batch_id == batch.id
        )
    ).all()
    now = utc_now()
    for item in rows:
        if item.status in {"queued", "running", "applying"}:
            item.status = "needs_attention"
            item.error = message
            item.finished_at = now
            job = db.get(JobMatch, item.job_match_id)
            if job is not None and job.review_status in {
                "queued",
                "running",
                "applying",
            }:
                job.review_status = "needs_attention"
    batch.completed_count = len(
        [row for row in rows if row.status not in {"queued", "running", "applying"}]
    )
    batch.successful_count = len(
        [row for row in rows if row.status in {"confirmed", "applied"}]
    )
    batch.attention_count = len(
        [row for row in rows if row.status in {"needs_attention", "manual_required"}]
    )
    batch.failed_count = len([row for row in rows if row.status == "failed"])
    batch.status = "needs_attention"
    batch.finished_at = now


def reconcile_interrupted_work() -> dict[str, int]:
    """Terminalize work that was in-flight when the previous process stopped.

    Real application work is never automatically retried because submission may
    have happened immediately before the interruption. Those items are surfaced
    as ``needs_attention`` instead.
    """

    counts = {"tasks": 0, "batches": 0, "searches": 0, "connections": 0}
    handled_batches: set[int] = set()
    handled_searches: set[int] = set()
    handled_connections: set[tuple[int, str]] = set()
    now = utc_now()

    with SessionLocal.begin() as db:
        running_tasks = db.scalars(
            select(AutomationTask).where(AutomationTask.status == "running")
        ).all()
        for task in running_tasks:
            payload = dict(task.payload or {})
            task.status = "failed"
            task.error = INTERRUPTED_MESSAGE
            task.locked_at = None
            task.finished_at = now
            counts["tasks"] += 1

            if task.task_type == "apply_batch" and payload.get("batch_id"):
                batch = db.get(ApplicationBatch, int(payload["batch_id"]))
                if batch is not None:
                    _finish_batch_as_attention(db, batch)
                    handled_batches.add(batch.id)
                    counts["batches"] += 1
            elif task.task_type == "search_jobs" and payload.get("search_run_id"):
                run = db.get(SearchRun, int(payload["search_run_id"]))
                if run is not None:
                    run.status = "failed"
                    run.error = INTERRUPTED_MESSAGE
                    run.finished_at = now
                    handled_searches.add(run.id)
                    counts["searches"] += 1
            elif task.task_type == "connect_platform":
                platform = str(payload.get("platform") or "").strip().lower()
                user_id = int(payload.get("user_id") or task.user_id)
                if platform:
                    connection = db.scalar(
                        select(PlatformConnection).where(
                            PlatformConnection.user_id == user_id,
                            PlatformConnection.platform == platform,
                        )
                    )
                    if connection is not None:
                        connection.status = "needs_attention"
                        connection.last_error = INTERRUPTED_MESSAGE
                        handled_connections.add((user_id, platform))
                        counts["connections"] += 1

        orphan_batches = db.scalars(
            select(ApplicationBatch).where(
                ApplicationBatch.status.in_(("running", "applying"))
            )
        ).all()
        for batch in orphan_batches:
            if batch.id not in handled_batches:
                _finish_batch_as_attention(db, batch)
                counts["batches"] += 1

        orphan_searches = db.scalars(
            select(SearchRun).where(SearchRun.status == "running")
        ).all()
        for run in orphan_searches:
            if run.id not in handled_searches:
                run.status = "failed"
                run.error = INTERRUPTED_MESSAGE
                run.finished_at = now
                counts["searches"] += 1

        orphan_connections = db.scalars(
            select(PlatformConnection).where(
                PlatformConnection.status == "connecting"
            )
        ).all()
        for connection in orphan_connections:
            key = (connection.user_id, connection.platform)
            if key not in handled_connections:
                connection.status = "needs_attention"
                connection.last_error = INTERRUPTED_MESSAGE
                counts["connections"] += 1

    return counts
