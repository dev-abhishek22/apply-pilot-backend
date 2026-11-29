"""Factory for queue handlers used by FastAPI or a standalone worker."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Mapping

from automation.classification import CandidateSnapshot
from automation.pipeline import (
    ApplicationBatchRequest,
    ApplicationPersistence,
    SearchPersistence,
    SearchRequest,
    run_application_batch,
    run_search,
)
from automation.queue import TaskEnvelope


def search_handler(
    persistence: SearchPersistence,
) -> Callable[[TaskEnvelope], Awaitable[dict[str, Any]]]:
    async def handle(task: TaskEnvelope) -> dict[str, Any]:
        payload = task.payload
        request = SearchRequest(
            search_run_id=payload["search_run_id"],
            candidate=CandidateSnapshot.from_mapping(payload["candidate"]),
            keywords=tuple(payload.get("keywords") or ()),
            preferred_keywords=tuple(payload.get("preferred_keywords") or ()),
            excluded_keywords=tuple(payload.get("excluded_keywords") or ()),
            location=str(payload.get("location") or "India"),
            platforms=tuple(payload.get("platforms") or ()),
            days=int(payload.get("days") or 30),
            max_results=int(payload.get("max_results") or 100),
            remote=bool(payload.get("remote", False)),
            fetch_linkedin_descriptions=bool(
                payload.get("fetch_linkedin_descriptions", True)
            ),
            companies=tuple(payload.get("companies") or ()),
            company_search_mode=str(
                payload.get("company_search_mode") or "targeted"
            ),
        )
        return await run_search(request, persistence)

    return handle


def application_handler(
    persistence: ApplicationPersistence,
) -> Callable[[TaskEnvelope], Awaitable[dict[str, Any]]]:
    async def handle(task: TaskEnvelope) -> dict[str, Any]:
        payload = task.payload
        request = ApplicationBatchRequest(
            batch_id=payload["batch_id"],
            jobs=tuple(dict(job) for job in payload.get("jobs") or ()),
            max_applications=int(payload.get("max_applications") or 10),
            max_per_company=int(payload.get("max_per_company") or 10),
            company_window_days=int(payload.get("company_window_days") or 1),
            form_answer_rules=tuple(
                (str(question), str(answer))
                for question, answer in dict(
                    payload.get("form_answer_rules") or {}
                ).items()
                if str(question).strip() and str(answer).strip()
            ),
            resume_path=(str(payload["resume_path"]) if payload.get("resume_path") else None),
            headless=bool(payload.get("headless", True)),
        )
        return await run_application_batch(request, persistence)

    return handle
