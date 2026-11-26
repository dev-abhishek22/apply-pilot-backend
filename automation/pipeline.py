"""Search and bulk-application orchestration independent of the web layer."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from automation.classification import CandidateSnapshot, classify_jobs
from tools.apply import bulk_apply
from tools.search import search_jobs

logger = logging.getLogger(__name__)


class SearchPersistence(Protocol):
    async def search_started(self, search_run_id: int | str) -> None: ...

    async def platform_finished(
        self,
        search_run_id: int | str,
        platform: str,
        *,
        discovered_count: int,
        error: str | None = None,
    ) -> None: ...

    async def save_discovered_jobs(
        self,
        search_run_id: int | str,
        jobs: list[dict[str, Any]],
    ) -> int: ...

    async def search_finished(
        self,
        search_run_id: int | str,
        *,
        discovered_count: int,
        saved_count: int,
        error: str | None = None,
    ) -> None: ...


class ApplicationPersistence(Protocol):
    async def batch_started(self, batch_id: int | str) -> None: ...

    async def record_outcome(
        self, batch_id: int | str, outcome: dict[str, Any]
    ) -> None: ...

    async def batch_finished(
        self, batch_id: int | str, summary: dict[str, Any]
    ) -> None: ...

    async def batch_failed(
        self, batch_id: int | str, error: str
    ) -> None: ...


@dataclass(frozen=True)
class SearchRequest:
    search_run_id: int | str
    candidate: CandidateSnapshot
    keywords: tuple[str, ...]
    location: str = "India"
    platforms: tuple[str, ...] = ("linkedin", "naukri", "hirist")
    days: int = 30
    remote: bool = False
    fetch_linkedin_descriptions: bool = True


@dataclass(frozen=True)
class ApplicationBatchRequest:
    batch_id: int | str
    jobs: tuple[dict[str, Any], ...]
    max_applications: int
    max_per_company: int = 2
    company_window_days: int = 1
    resume_path: str | None = None
    headless: bool = True


def canonical_job_url(url: str) -> str:
    """Normalize tracking-only variations for lossless discovery deduplication."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    drop = {
        "ref",
        "trk",
        "trackingid",
        "jobpos",
        "originalsubdomain",
        "lipi",
    }
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in drop
    ]
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path.rstrip("/") or "/",
            urlencode(sorted(query)),
            "",
        )
    )


async def run_search(
    request: SearchRequest, persistence: SearchPersistence
) -> dict[str, Any]:
    """Discover every valid listing, classify it, and persist it.

    A platform failure is partial: other platform results are still saved and
    the run completes with an ``errors`` map for transparent UI reporting.
    """
    await persistence.search_started(request.search_run_id)
    by_url: dict[str, dict[str, Any]] = {}
    platform_counts: dict[str, int] = {}
    errors: dict[str, str] = {}

    for platform in request.platforms:
        platform_jobs: list[dict[str, Any]] = []
        platform_notices: list[str] = []
        try:
            for keyword in request.keywords:
                found = await search_jobs(
                    keywords=[keyword],
                    location=request.location,
                    experience_years=max(0, int(request.candidate.experience_years)),
                    remote=request.remote,
                    platforms=[platform],
                    days=request.days,
                    fetch_jd=(
                        request.fetch_linkedin_descriptions
                        if platform == "linkedin"
                        else False
                    ),
                )
                for job in found:
                    title = str(job.get("title") or "")
                    if (
                        title.startswith("[")
                        and float(job.get("match_score") or 0) == 0
                        and not str(job.get("company") or "").strip()
                    ):
                        # Legacy scrapers represent login/CAPTCHA conditions as
                        # zero-score pseudo listings. Surface them as platform
                        # errors; never persist them as jobs.
                        platform_notices.append(title)
                        continue
                    job["search_keyword"] = keyword
                    job["search_location"] = request.location
                    platform_jobs.append(job)
                    url = canonical_job_url(
                        str(job.get("apply_url") or job.get("source_url") or "")
                    )
                    if not url:
                        # Classification will retain it as excluded, keyed by a
                        # stable platform/title/company fallback for this run.
                        url = "missing://" + "|".join(
                            str(job.get(key) or "")
                            for key in ("platform", "title", "company")
                        )
                    existing = by_url.get(url)
                    if existing is None or float(job.get("match_score") or 0) > float(
                        existing.get("match_score") or 0
                    ):
                        by_url[url] = job
            platform_counts[platform] = len(
                {
                    normalized
                    for job in platform_jobs
                    if (normalized := canonical_job_url(
                        str(job.get("apply_url") or job.get("source_url") or "")
                    ))
                }
            )
            platform_error = "; ".join(dict.fromkeys(platform_notices)) or None
            if platform_error:
                errors[platform] = platform_error
            await persistence.platform_finished(
                request.search_run_id,
                platform,
                discovered_count=platform_counts[platform],
                error=platform_error,
            )
        except Exception as exc:
            logger.exception("Search platform %s failed", platform)
            errors[platform] = str(exc)
            await persistence.platform_finished(
                request.search_run_id,
                platform,
                discovered_count=0,
                error=str(exc),
            )

    classified = classify_jobs(by_url.values(), request.candidate)
    saved_count = 0
    error_text: str | None = None
    try:
        saved_count = await persistence.save_discovered_jobs(
            request.search_run_id, classified
        )
    except Exception as exc:
        logger.exception("Persisting search %s failed", request.search_run_id)
        error_text = str(exc)
    await persistence.search_finished(
        request.search_run_id,
        discovered_count=len(classified),
        saved_count=saved_count,
        error=error_text,
    )
    if error_text:
        raise RuntimeError(error_text)
    return {
        "search_run_id": request.search_run_id,
        "discovered_count": len(classified),
        "saved_count": saved_count,
        "platform_counts": platform_counts,
        "platform_errors": errors,
    }


def application_outcomes(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize the legacy bulk_apply response into auditable states."""
    outcomes: list[dict[str, Any]] = []

    for item in result.get("applied", ()) or ():
        confirmed = item.get("success") is True and bool(item.get("confirmation"))
        outcomes.append(
            {
                **dict(item),
                "outcome_status": "confirmed" if confirmed else "needs_attention",
                "confirmation": item.get("confirmation"),
                **(
                    {}
                    if confirmed
                    else {
                        "attention_reason": (
                            "Application result lacked observed submission confirmation; "
                            "final state is uncertain"
                        )
                    }
                ),
            }
        )
    for item in result.get("manual_required", ()) or ():
        outcomes.append(
            {
                **dict(item),
                "outcome_status": "manual_required",
                "attention_reason": item.get("error") or item.get("reason"),
            }
        )
    for item in result.get("skipped", ()) or ():
        outcomes.append(
            {
                **dict(item),
                "outcome_status": "skipped",
                "attention_reason": item.get("reason"),
            }
        )
    for item in result.get("failed", ()) or ():
        error = str(item.get("error") or "Application failed")
        needs_attention = bool(item.get("captcha")) or any(
            phrase in error.lower()
            for phrase in (
                "captcha",
                "otp",
                "verification",
                "required question",
                "manual",
                "login",
                "confirmation",
                "uncertain",
                "final state",
            )
        )
        outcomes.append(
            {
                **dict(item),
                "outcome_status": "needs_attention" if needs_attention else "failed",
                "attention_reason": error,
            }
        )
    return outcomes


def _application_identity(item: Mapping[str, Any]) -> tuple[str, str]:
    """Return the stable identity used to reconcile worker results to a batch."""
    job_id = item.get("job_match_id") or item.get("id")
    if job_id not in (None, ""):
        return ("id", str(job_id))
    url = str(item.get("apply_url") or item.get("source_url") or "").strip()
    if url:
        return ("url", canonical_job_url(url))
    fallback = "|".join(
        str(item.get(key) or "").strip().casefold()
        for key in ("platform", "title", "company")
    )
    return ("fallback", fallback)


def _reconcile_application_outcomes(
    request: ApplicationBatchRequest,
    result: Mapping[str, Any],
    outcomes: list[dict[str, Any]],
) -> int:
    """Append a terminal result for every selected job omitted by the worker.

    The legacy browser worker may return early (for example when a resume is
    missing) or stop selecting once a batch cap is reached. A durable batch
    must still account for every row the user selected instead of leaving
    silent ``queued`` items behind.
    """
    seen = {_application_identity(outcome) for outcome in outcomes}
    summary = result.get("summary") or {}
    worker_error = str(summary.get("error") or "").strip()
    added = 0
    for raw_job in request.jobs:
        identity = _application_identity(raw_job)
        if identity in seen:
            continue
        job = dict(raw_job)
        if worker_error:
            status = "needs_attention"
            reason = worker_error
        else:
            status = "skipped"
            reason = (
                "Not processed before the batch ended; the application limit "
                "or an earlier validation may have stopped this job."
            )
        outcomes.append(
            {
                **job,
                "outcome_status": status,
                "attention_reason": reason,
                "synthetic_outcome": True,
            }
        )
        seen.add(identity)
        added += 1
    return added


def _application_summary(
    result: Mapping[str, Any],
    outcomes: list[dict[str, Any]],
    *,
    reconciled_count: int,
) -> dict[str, Any]:
    summary = dict(result.get("summary") or {})
    counts = {
        status: sum(1 for item in outcomes if item.get("outcome_status") == status)
        for status in (
            "confirmed",
            "manual_required",
            "needs_attention",
            "failed",
            "skipped",
        )
    }
    summary.update(
        {
            "total_processed": len(outcomes),
            "applied": counts["confirmed"],
            "confirmed": counts["confirmed"],
            "manual_required": counts["manual_required"],
            "needs_attention": counts["needs_attention"],
            "failed": counts["failed"],
            "skipped": counts["skipped"],
            "terminal_count": len(outcomes),
            "reconciled_count": reconciled_count,
        }
    )
    return summary


async def run_application_batch(
    request: ApplicationBatchRequest,
    persistence: ApplicationPersistence,
) -> dict[str, Any]:
    await persistence.batch_started(request.batch_id)
    try:
        result = await bulk_apply(
            jobs=list(request.jobs),
            max_applications=request.max_applications,
            dry_run=False,
            max_per_company=request.max_per_company,
            company_window_days=request.company_window_days,
            resume_path=request.resume_path,
            headless=request.headless,
        )
        outcomes = application_outcomes(result)
        reconciled_count = _reconcile_application_outcomes(
            request, result, outcomes
        )
        for outcome in outcomes:
            await persistence.record_outcome(request.batch_id, outcome)
        summary = _application_summary(
            result, outcomes, reconciled_count=reconciled_count
        )
        await persistence.batch_finished(request.batch_id, summary)
        return {
            "batch_id": request.batch_id,
            "summary": summary,
            "outcomes": outcomes,
        }
    except Exception as exc:
        logger.exception("Application batch %s failed", request.batch_id)
        try:
            await persistence.batch_failed(request.batch_id, str(exc))
        except Exception:
            logger.exception(
                "Failed to persist terminal state for batch %s", request.batch_id
            )
        raise
