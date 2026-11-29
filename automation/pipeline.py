"""Search and bulk-application orchestration independent of the web layer."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from automation.classification import CandidateSnapshot, classify_jobs
from automation.application_preview import (
    delete_application_preview,
    store_application_preview,
)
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

    async def item_started(
        self, batch_id: int | str, event: dict[str, Any]
    ) -> None: ...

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
    preferred_keywords: tuple[str, ...] = ()
    excluded_keywords: tuple[str, ...] = ()
    location: str = "India"
    platforms: tuple[str, ...] = ("linkedin", "naukri", "hirist")
    days: int = 30
    max_results: int = 100
    remote: bool = False
    fetch_linkedin_descriptions: bool = True
    companies: tuple[str, ...] = ()
    company_search_mode: str = "targeted"


@dataclass(frozen=True)
class ApplicationBatchRequest:
    batch_id: int | str
    jobs: tuple[dict[str, Any], ...]
    max_applications: int
    max_per_company: int = 10
    company_window_days: int = 1
    form_answer_rules: tuple[tuple[str, str], ...] = ()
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


_LEGAL_COMPANY_SUFFIXES = {
    "co",
    "company",
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "limited",
    "llc",
    "ltd",
    "plc",
    "private",
    "pvt",
}
_ALLOWED_COMPANY_EXPANSION_TOKENS = _LEGAL_COMPANY_SUFFIXES | {
    "center",
    "centre",
    "development",
    "india",
    "platforms",
}
MAX_COMPANY_SEARCH_QUERIES = 60


def normalize_company_name(value: str) -> tuple[str, ...]:
    """Return comparable company-name tokens without unsafe substrings.

    Legal suffixes are stripped only from the end.  Keeping whole tokens lets
    ``Apple`` match ``Apple India Pvt Ltd`` without matching ``Pineapple``.
    """
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ")
    tokens = "".join(
        char if char.isalnum() else " " for char in text
    ).split()
    while tokens and tokens[-1] in _LEGAL_COMPANY_SUFFIXES:
        tokens.pop()
    return tuple(tokens)


def match_target_company(observed: str, targets: Iterable[str]) -> str | None:
    """Resolve a scraped employer to one selected catalog company.

    Prefer false negatives: beyond an exact normalized name, only a leading
    selected brand followed entirely by known legal/entity descriptors is
    accepted.  Raw substrings, reverse-prefixes, and arbitrary token subsets
    are deliberately rejected.
    """
    observed_tokens = normalize_company_name(observed)
    if not observed_tokens:
        return None
    for target in targets:
        target_name = str(target or "").strip()
        target_tokens = normalize_company_name(target_name)
        if not target_tokens:
            continue
        if observed_tokens == target_tokens:
            return target_name
        if (
            len(observed_tokens) > len(target_tokens)
            and observed_tokens[: len(target_tokens)] == target_tokens
            and all(
                token in _ALLOWED_COMPANY_EXPANSION_TOKENS
                for token in observed_tokens[len(target_tokens) :]
            )
        ):
            return target_name
    return None


def _unique_nonempty(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        clean = str(value or "").strip()
        key = clean.casefold()
        if clean and key not in seen:
            seen.add(key)
            result.append(clean)
    return tuple(result)


def _company_search_queries(
    keywords: Iterable[str], companies: Iterable[str]
) -> list[str]:
    """Build stable role/company query combinations for platform searches."""
    clean_keywords = _unique_nonempty(keywords)
    clean_companies = _unique_nonempty(companies)
    query_count = len(clean_keywords) * len(clean_companies)
    if query_count > MAX_COMPANY_SEARCH_QUERIES:
        raise ValueError(
            "Company-targeted search is limited to "
            f"{MAX_COMPANY_SEARCH_QUERIES} role/company combinations; "
            f"this request has {query_count}. Reduce selected roles or companies."
        )
    return [
        f"{keyword} {company}"
        for company in clean_companies
        for keyword in clean_keywords
    ]


def _best_search_keyword(title: str, keywords: Iterable[str]) -> str:
    clean_keywords = _unique_nonempty(keywords)
    if not clean_keywords:
        return ""
    title_tokens = set(re.findall(r"[a-z0-9]+", str(title or "").casefold()))
    return max(
        clean_keywords,
        key=lambda keyword: len(
            title_tokens
            & set(re.findall(r"[a-z0-9]+", keyword.casefold()))
        ),
    )


def _technology_pattern(term: str) -> re.Pattern[str] | None:
    """Compile a word-aware skill matcher.

    Plain ``java`` therefore matches ``Java`` but not ``JavaScript``. Dotted
    names such as ``Node.js`` also match the common ``Node JS`` and ``NodeJS``
    spellings used by job boards.
    """
    normalized = unicodedata.normalize("NFKC", str(term or "")).casefold().strip()
    if not normalized:
        return None
    if normalized in {"c#", "c++"}:
        suffix = r"\#" if normalized == "c#" else r"\+\+"
        return re.compile(rf"(?<![a-z0-9])c\s*{suffix}(?![a-z0-9])")
    tokens = re.findall(r"[a-z0-9]+", normalized)
    if not tokens:
        return None
    expression = r"[\s._+#/\-]*".join(re.escape(token) for token in tokens)
    return re.compile(rf"(?<![a-z0-9]){expression}(?![a-z0-9])")


def _job_filter_text(job: Mapping[str, Any]) -> str:
    values: list[str] = []
    for key in (
        "title",
        "description",
        "skills",
        "requirements",
        "technologies",
        "tech_stack",
    ):
        value = job.get(key)
        if isinstance(value, Mapping):
            values.extend(str(item) for item in value.keys())
            values.extend(str(item) for item in value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            values.extend(str(item) for item in value)
        elif value not in (None, ""):
            values.append(str(value))
    return unicodedata.normalize("NFKC", " ".join(values)).casefold()


def _matches_technology_filters(
    job: Mapping[str, Any],
    preferred_keywords: Iterable[str],
    excluded_keywords: Iterable[str],
) -> bool:
    text = _job_filter_text(job)
    excluded = [
        pattern
        for term in excluded_keywords
        if (pattern := _technology_pattern(term)) is not None
    ]
    if any(pattern.search(text) for pattern in excluded):
        return False
    preferred = [
        pattern
        for term in preferred_keywords
        if (pattern := _technology_pattern(term)) is not None
    ]
    return not preferred or any(pattern.search(text) for pattern in preferred)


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
    target_companies = _unique_nonempty(request.companies)
    preferred_keywords = _unique_nonempty(request.preferred_keywords)
    excluded_keywords = _unique_nonempty(request.excluded_keywords)
    company_search_mode = (
        "broad_filter"
        if request.company_search_mode == "broad_filter"
        else "targeted"
    )
    target_queries: list[str] = []
    if target_companies and company_search_mode == "targeted":
        try:
            target_queries = _company_search_queries(
                request.keywords, target_companies
            )
        except ValueError as exc:
            await persistence.search_finished(
                request.search_run_id,
                discovered_count=0,
                saved_count=0,
                error=str(exc),
            )
            raise

    def retain_job(
        job: dict[str, Any],
        *,
        keyword: str | None,
        platform_jobs: list[dict[str, Any]],
        platform_notices: list[str],
    ) -> None:
        title = str(job.get("title") or "")
        if (
            title.startswith("[")
            and float(job.get("match_score") or 0) == 0
            and not str(job.get("company") or "").strip()
        ):
            # Legacy scrapers represent login/CAPTCHA conditions as zero-score
            # pseudo listings. Surface them as platform errors; never persist.
            platform_notices.append(title)
            return

        if not _matches_technology_filters(
            job,
            preferred_keywords,
            excluded_keywords,
        ):
            return

        if target_companies:
            target = match_target_company(
                str(job.get("company") or ""), target_companies
            )
            if target is None:
                return
            job["target_company"] = target
            keyword = _best_search_keyword(title, request.keywords)

        job["search_keyword"] = keyword or ""
        job["search_location"] = request.location
        platform_jobs.append(job)
        url = canonical_job_url(
            str(job.get("apply_url") or job.get("source_url") or "")
        )
        if not url:
            # Classification will retain it as excluded, keyed by a stable
            # platform/title/company fallback for this run.
            url = "missing://" + "|".join(
                str(job.get(key) or "")
                for key in ("platform", "title", "company")
            )
        existing = by_url.get(url)
        if existing is None or float(job.get("match_score") or 0) > float(
            existing.get("match_score") or 0
        ):
            by_url[url] = job

    for platform in request.platforms:
        platform_jobs: list[dict[str, Any]] = []
        platform_notices: list[str] = []
        try:
            if target_companies and company_search_mode == "targeted":
                found = await search_jobs(
                    keywords=list(request.keywords),
                    location=request.location,
                    experience_years=max(0, int(request.candidate.experience_years)),
                    remote=request.remote,
                    platforms=[platform],
                    days=request.days,
                    # Company fan-out can visit dozens of result pages. Keep
                    # discovery card-only; job-detail browsing happens later
                    # for the retained, profile-scored listings.
                    fetch_jd=False,
                    search_queries=target_queries,
                )
                for job in found:
                    retain_job(
                        job,
                        keyword=None,
                        platform_jobs=platform_jobs,
                        platform_notices=platform_notices,
                    )
            else:
                # Ordinary searches and broad company-filter searches make one
                # request per role. Broad mode filters the returned cards by
                # the selected company snapshot in ``retain_job`` instead of
                # expanding every role/company combination into portal visits.
                for keyword in request.keywords:
                    found = await search_jobs(
                        keywords=[keyword],
                        location=request.location,
                        experience_years=max(
                            0, int(request.candidate.experience_years)
                        ),
                        remote=request.remote,
                        platforms=[platform],
                        days=request.days,
                        fetch_jd=(
                            request.fetch_linkedin_descriptions
                            if platform == "linkedin" and not target_companies
                            else False
                        ),
                    )
                    for job in found:
                        retain_job(
                            job,
                            keyword=keyword,
                            platform_jobs=platform_jobs,
                            platform_notices=platform_notices,
                        )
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
    max_results = max(1, min(int(request.max_results), 500))
    selected = classified[:max_results]
    selected_platform_counts = dict(
        Counter(str(job.get("platform") or "unknown") for job in selected)
    )
    saved_count = 0
    error_text: str | None = None
    try:
        saved_count = await persistence.save_discovered_jobs(
            request.search_run_id, selected
        )
    except Exception as exc:
        logger.exception("Persisting search %s failed", request.search_run_id)
        error_text = str(exc)
    await persistence.search_finished(
        request.search_run_id,
        discovered_count=len(selected),
        saved_count=saved_count,
        error=error_text,
    )
    if error_text:
        raise RuntimeError(error_text)
    return {
        "search_run_id": request.search_run_id,
        "discovered_count": len(selected),
        "candidate_count": len(classified),
        "saved_count": saved_count,
        "max_results": max_results,
        "platform_counts": selected_platform_counts,
        "candidate_platform_counts": platform_counts,
        "platform_errors": errors,
        "target_companies": list(target_companies),
        "company_search_mode": company_search_mode,
        "preferred_keywords": list(preferred_keywords),
        "excluded_keywords": list(excluded_keywords),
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
    await asyncio.to_thread(delete_application_preview, request.batch_id)
    await persistence.batch_started(request.batch_id)
    try:
        async def persist_started(event: dict[str, Any]) -> None:
            await persistence.item_started(request.batch_id, event)

        async def persist_preview(
            frame: bytes,
            _event: dict[str, Any],
        ) -> None:
            await asyncio.to_thread(
                store_application_preview,
                request.batch_id,
                frame,
            )

        result = await bulk_apply(
            jobs=list(request.jobs),
            max_applications=request.max_applications,
            dry_run=False,
            max_per_company=request.max_per_company,
            company_window_days=request.company_window_days,
            form_answer_rules=dict(request.form_answer_rules),
            resume_path=request.resume_path,
            headless=request.headless,
            progress_callback=persist_started,
            preview_callback=persist_preview,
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
