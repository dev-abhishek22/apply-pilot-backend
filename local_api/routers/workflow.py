from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import case, func, inspect, or_, select
from sqlalchemy.orm import Session

from automation.application_preview import read_application_preview
from automation.pipeline import canonical_job_url
from tools.session import SUPPORTED_PLATFORMS
from ..database import get_db
from ..deps import current_user
from ..form_answers import build_reviewed_form_answer_rules, is_reusable_form_question, normalize_form_question
from ..models import ApplicationBatch, ApplicationBatchItem, ApplicationEvent, ApplicationFormAnswer, AutomationTask, JobMatch, LegacyApplication, LegacyJob, PlatformConnection, Resume, SearchRun, TargetCompany, User, utc_now
from ..schemas import ApplicationBatchActivityRead, ApplicationBatchCreate, ApplicationBatchPage, ApplicationBatchRead, ApplicationHistoryRead, ApplicationRetryRequest, FormAnswerRead, FormAnswerReviewUpdate, JobBulkStatusRead, JobBulkStatusUpdate, JobImportRequest, JobRead, JobUpdate, PaginatedResponse, ResumeRead, SearchRunCreate, SearchRunRead, TaskRead
from ..services import candidate_snapshot, load_full_profile
from .connections import has_state


router = APIRouter(prefix="/v1", tags=["workflow"])
_DYNAMIC_BLOCKERS = {"missing_active_resume", "platform_not_connected"}
_RETRYABLE_APPLICATION_STATUSES = {"failed", "needs_attention"}
_ACTIVE_APPLICATION_STATUSES = {"queued", "running", "applying"}
_SUCCESSFUL_APPLICATION_STATUSES = {
    "applied",
    "submitted",
    "confirmed",
    "manual_applied",
}
_DISMISSED_JOB_STATUS = "dismissed"


def _page_payload(items: list, total: int, page: int, page_size: int) -> dict:
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }


def _effective_page_size(page_size: int, limit: int | None) -> int:
    """Keep the former ``limit`` query parameter working for old clients."""
    return limit if limit is not None else page_size


def enqueue(db: Session, user_id: int, task_type: str, payload: dict) -> AutomationTask:
    task = AutomationTask(user_id=user_id, task_type=task_type, payload=payload)
    db.add(task); db.flush(); return task


def _valid_web_url(value: str | None) -> bool:
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _job_payload(job: JobMatch) -> dict:
    return {
        "id": job.id,
        "job_match_id": job.id,
        "platform": job.platform,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "salary": job.salary,
        "description": job.description,
        "apply_url": job.source_url,
        "source_url": job.source_url,
        "external_apply_url": job.external_apply_url,
        "apply_mode": job.apply_mode,
        "match_score": float(job.match_score or 0),
        "experience_min": float(job.experience_min) if job.experience_min is not None else None,
        "experience_max": float(job.experience_max) if job.experience_max is not None else None,
        "posted_days_ago": job.posted_days_ago,
    }


def _refresh_dynamic_readiness(db: Session, user_id: int, job: JobMatch) -> list[str]:
    explanation = dict(job.match_explanation or {})
    blockers = [
        str(value)
        for value in explanation.get("blockers") or []
        if str(value) not in _DYNAMIC_BLOCKERS
    ]
    active_resume = db.scalar(
        select(Resume).where(
            Resume.user_id == user_id,
            Resume.is_active.is_(True),
        ).order_by(Resume.created_at.desc()).limit(1)
    )
    if active_resume is None or not Path(active_resume.storage_path).is_file():
        blockers.append("missing_active_resume")
    if not has_state(job.platform):
        blockers.append("platform_not_connected")
    if not _valid_web_url(job.source_url):
        blockers.append("missing_or_invalid_url")
    if job.apply_mode != "auto":
        blockers.append(
            "external_application" if job.apply_mode == "external" else "unknown_application_flow"
        )
    if job.review_status in {"applied", "manual_applied"}:
        blockers.append("already_applied")
    blockers = list(dict.fromkeys(blockers))
    explanation["blockers"] = blockers
    job.match_explanation = explanation
    job.automation_ready = not blockers
    return blockers


def import_legacy_jobs(db: Session, user_id: int) -> int:
    if not inspect(db.get_bind()).has_table("jobs"):
        return 0
    imported = 0
    for old in db.scalars(select(LegacyJob)).all():
        source_url = old.source_url if _valid_web_url(old.source_url) else ""
        normalized = canonical_job_url(source_url) or "missing://" + hashlib.sha256(
            f"{old.platform}|{old.title}|{old.company}".encode("utf-8")
        ).hexdigest()
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        exists = db.scalar(select(JobMatch.id).where(JobMatch.user_id == user_id, JobMatch.url_hash == digest))
        if exists: continue
        mode = old.apply_mode or "unknown"
        state = "manual_required" if mode == "external" else ("recommended" if float(old.match_score or 0) >= .5 else "needs_review")
        db.add(JobMatch(user_id=user_id, platform=old.platform, title=old.title, company=old.company,
                        location=old.location, salary=old.salary, description=old.description,
                        source_url=source_url,
                        external_apply_url=(
                            old.external_apply_url
                            if _valid_web_url(old.external_apply_url)
                            else None
                        ),
                        url_hash=digest, apply_mode=mode, match_score=old.match_score or 0,
                        experience_min=old.experience_min, experience_max=old.experience_max,
                        posted_days_ago=old.posted_days_ago, recommendation_state=state,
                        automation_ready=mode == "auto", review_status=old.review_status or "new",
                        match_explanation={"source": "legacy_import"}, warning_reasons=[]))
        imported += 1
    if imported: db.flush()
    return imported


def _lock_user(db: Session, user_id: int) -> None:
    owner_id = db.scalar(
        select(User.id).where(User.id == user_id).with_for_update()
    )
    if owner_id is None:
        raise HTTPException(status_code=404, detail="Owner account not found")


def _normalized_application_status(status: str | None) -> str:
    value = str(status or "").strip().lower()
    return "applied" if value in _SUCCESSFUL_APPLICATION_STATUSES else value


def _has_successful_application(db: Session, user_id: int, job: JobMatch) -> bool:
    batch_success = db.scalar(
        select(ApplicationBatchItem.id)
        .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
        .where(
            ApplicationBatch.user_id == user_id,
            ApplicationBatchItem.job_match_id == job.id,
            ApplicationBatchItem.status.in_(("confirmed", "applied")),
        )
        .limit(1)
    )
    if batch_success is not None:
        return True
    if not inspect(db.get_bind()).has_table("applications"):
        return False
    target_url = canonical_job_url(job.source_url)
    if not target_url:
        return False
    successful_urls = db.scalars(
        select(LegacyApplication.apply_url).where(
            LegacyApplication.status.in_(_SUCCESSFUL_APPLICATION_STATUSES)
        )
    ).all()
    return any(canonical_job_url(url) == target_url for url in successful_urls)


@router.post("/search-runs", response_model=SearchRunRead, status_code=202)
def create_search(payload: SearchRunCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    invalid = sorted(set(payload.platforms) - set(SUPPORTED_PLATFORMS))
    if invalid: raise HTTPException(status_code=400, detail=f"Unsupported platforms: {', '.join(invalid)}")
    company_ids = list(dict.fromkeys(payload.company_ids))
    companies_by_id = {
        company.id: company
        for company in db.scalars(
            select(TargetCompany).where(
                TargetCompany.user_id == user.id,
                TargetCompany.id.in_(company_ids),
            )
        ).all()
    } if company_ids else {}
    missing_ids = [company_id for company_id in company_ids if company_id not in companies_by_id]
    if missing_ids:
        raise HTTPException(
            status_code=400,
            detail="One or more selected companies are unavailable",
        )
    target_companies = [companies_by_id[company_id].name for company_id in company_ids]
    run = SearchRun(
        user_id=user.id,
        target_companies=target_companies,
        **payload.model_dump(exclude={"company_ids", "company_search_mode"}),
    ); db.add(run); db.flush()
    enqueue(
        db,
        user.id,
        "search_jobs",
        {
            "user_id": user.id,
            "search_run_id": run.id,
            "candidate": candidate_snapshot(db, user.id, max_days_old=payload.max_age_days),
            "keywords": list(payload.keywords),
            "preferred_keywords": list(payload.preferred_keywords),
            "excluded_keywords": list(payload.excluded_keywords),
            "location": payload.location,
            "platforms": list(payload.platforms),
            "days": payload.max_age_days,
            "max_results": payload.max_results,
            "remote": payload.remote,
            "companies": target_companies,
            "company_search_mode": payload.company_search_mode,
            "fetch_linkedin_descriptions": True,
        },
    )
    db.commit(); db.refresh(run); return run


@router.get("/search-runs", response_model=PaginatedResponse[SearchRunRead])
def list_searches(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=500, deprecated=True),
    status: str | None = Query(default=None, max_length=32),
    active: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    size = _effective_page_size(page_size, limit)
    conditions = [SearchRun.user_id == user.id]
    if active:
        conditions.append(SearchRun.status.in_(("queued", "running")))
    elif status:
        conditions.append(SearchRun.status == status)
    total = int(db.scalar(select(func.count(SearchRun.id)).where(*conditions)) or 0)
    rows = db.scalars(
        select(SearchRun)
        .where(*conditions)
        .order_by(SearchRun.created_at.desc(), SearchRun.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    return _page_payload(rows, total, page, size)


@router.get("/search-runs/{run_id}", response_model=SearchRunRead)
def get_search(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(SearchRun).where(SearchRun.id == run_id, SearchRun.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Search run not found")
    return row


@router.get("/jobs", response_model=PaginatedResponse[JobRead])
def list_jobs(recommendation: str | None = None, review_status: str | None = None,
              platform: str | None = None, min_score: float = Query(default=0, ge=0, le=1),
              q: str | None = Query(default=None, max_length=255),
              page: int = Query(default=1, ge=1),
              page_size: int = Query(default=25, ge=1, le=100),
              limit: int | None = Query(default=None, ge=1, le=500, deprecated=True),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    import_legacy_jobs(db, user.id); db.commit()
    size = _effective_page_size(page_size, limit)
    stmt = select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.match_score >= min_score)
    if recommendation:
        stmt = stmt.where(JobMatch.recommendation_state == recommendation)
        # Recommendation views are actionable queues. A dismissed job stays
        # available in its dedicated workflow view but must not leak back into
        # Recommended, Needs review, or Manual.
        stmt = stmt.where(JobMatch.review_status != _DISMISSED_JOB_STATUS)
        if recommendation == "recommended":
            stmt = stmt.where(
                JobMatch.review_status.notin_(_SUCCESSFUL_APPLICATION_STATUSES)
            )
    if review_status:
        stmt = stmt.where(
            JobMatch.review_status.in_(_SUCCESSFUL_APPLICATION_STATUSES)
            if review_status == "applied"
            else JobMatch.review_status == review_status
        )
    if platform: stmt = stmt.where(JobMatch.platform == platform)
    needle = str(q or "").strip()
    if needle:
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                JobMatch.title.ilike(pattern),
                JobMatch.company.ilike(pattern),
                JobMatch.description.ilike(pattern),
                JobMatch.location.ilike(pattern),
            )
        )
    total = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    rows = db.scalars(
        stmt.order_by(JobMatch.match_score.desc(), JobMatch.last_seen_at.desc(), JobMatch.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    for row in rows:
        _refresh_dynamic_readiness(db, user.id, row)
    db.commit()
    return _page_payload(rows, total, page, size)


@router.get("/jobs/counts", response_model=dict[str, int])
def job_tab_counts(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    """Return the counts used by each Jobs-page view.

    Recommendation and workflow views can overlap while a job is actionable,
    but confirmed applications are removed from Recommended. Keeping these
    rules identical to ``list_jobs`` makes every badge match its tab.
    """
    import_legacy_jobs(db, user.id)
    db.commit()
    row = db.execute(
        select(
            func.count(JobMatch.id),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (JobMatch.recommendation_state == "recommended")
                            & (JobMatch.review_status != _DISMISSED_JOB_STATUS)
                            & JobMatch.review_status.notin_(
                                _SUCCESSFUL_APPLICATION_STATUSES
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (JobMatch.recommendation_state == "needs_review")
                            & (JobMatch.review_status != _DISMISSED_JOB_STATUS),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (JobMatch.recommendation_state == "manual_required")
                            & (JobMatch.review_status != _DISMISSED_JOB_STATUS),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(func.sum(case((JobMatch.review_status == "saved", 1), else_=0)), 0),
            func.coalesce(func.sum(case((JobMatch.review_status == "queued", 1), else_=0)), 0),
            func.coalesce(func.sum(case((JobMatch.review_status == "applying", 1), else_=0)), 0),
            func.coalesce(
                func.sum(case((JobMatch.review_status == "needs_attention", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            JobMatch.review_status.in_(
                                _SUCCESSFUL_APPLICATION_STATUSES
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(func.sum(case((JobMatch.review_status == "failed", 1), else_=0)), 0),
            func.coalesce(
                func.sum(
                    case((JobMatch.review_status == _DISMISSED_JOB_STATUS, 1), else_=0)
                ),
                0,
            ),
        ).where(JobMatch.user_id == user.id)
    ).one()
    keys = (
        "all",
        "recommended",
        "review",
        "manual",
        "saved",
        "queued",
        "applying",
        "attention",
        "applied",
        "failed",
        "dismissed",
    )
    return {key: int(value or 0) for key, value in zip(keys, row, strict=True)}


@router.post("/jobs/bulk-status", response_model=JobBulkStatusRead)
def bulk_job_status(
    payload: JobBulkStatusUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Dismiss or restore an explicit, user-owned set of jobs atomically."""

    ids = list(payload.job_ids)
    rows = db.scalars(
        select(JobMatch)
        .where(JobMatch.user_id == user.id, JobMatch.id.in_(ids))
        .order_by(JobMatch.id)
        .with_for_update()
    ).all()
    if len(rows) != len(ids):
        # Keep ownership private and validate the whole selection before any
        # row is mutated, so mixed-owner/unknown batches cannot partially run.
        raise HTTPException(status_code=404, detail="One or more jobs were not found")

    if payload.action == "dismiss":
        active = [
            row for row in rows
            if row.review_status in (_ACTIVE_APPLICATION_STATUSES | _SUCCESSFUL_APPLICATION_STATUSES)
            or _has_successful_application(db, user.id, row)
        ]
        if active:
            raise HTTPException(
                status_code=409,
                detail="Queued, applying, or applied jobs cannot be dismissed",
            )

    updated = 0
    for row in rows:
        if payload.action == "dismiss":
            if (
                row.review_status == _DISMISSED_JOB_STATUS
                and row.user_decision == "dismiss"
                and not row.user_override
            ):
                continue
            row.review_status = _DISMISSED_JOB_STATUS
            row.user_decision = "dismiss"
            row.user_override = False
            updated += 1
        elif row.review_status == _DISMISSED_JOB_STATUS:
            row.review_status = "new"
            row.user_decision = None
            row.user_override = False
            updated += 1

    db.commit()
    return {
        "updated_count": updated,
        "review_status": _DISMISSED_JOB_STATUS if payload.action == "dismiss" else "new",
    }


@router.get("/jobs/{job_id}", response_model=JobRead)
def get_job(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(JobMatch).where(JobMatch.id == job_id, JobMatch.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Job not found")
    _refresh_dynamic_readiness(db, user.id, row)
    db.commit(); db.refresh(row)
    return row


@router.post("/jobs/import-url", response_model=JobRead, status_code=201)
def import_job_url(payload: JobImportRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    url = payload.url.strip()
    if not _valid_web_url(url):
        raise HTTPException(status_code=400, detail="Enter a valid http(s) job URL")
    digest = hashlib.sha256(canonical_job_url(url).encode("utf-8")).hexdigest()
    existing = db.scalar(select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.url_hash == digest))
    if existing:
        return existing
    hostname = (urlsplit(url).hostname or "external").lower()
    platform = next(
        (name for name in SUPPORTED_PLATFORMS if name in hostname),
        "external",
    )
    company = payload.company or hostname.removeprefix("www.")
    row = JobMatch(
        user_id=user.id,
        platform=platform,
        title=payload.title or "Imported job",
        company=company,
        location=payload.location,
        description=payload.description,
        source_url=url,
        external_apply_url=url,
        url_hash=digest,
        apply_mode="external",
        match_score=0,
        match_explanation={"source": "manual_url_import"},
        recommendation_state="manual_required",
        automation_ready=False,
        warning_reasons=["details_not_scored", "manual_application_required"],
        review_status="saved",
    )
    db.add(row); db.commit(); db.refresh(row); return row


@router.patch("/jobs/{job_id}", response_model=JobRead)
def patch_job(job_id: int, payload: JobUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(JobMatch).where(JobMatch.id == job_id, JobMatch.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Job not found")
    values = payload.model_dump(exclude_unset=True)
    dismissing = (
        values.get("user_decision") == "dismiss"
        or values.get("review_status") == _DISMISSED_JOB_STATUS
    )
    if dismissing:
        if (
            row.review_status in (_ACTIVE_APPLICATION_STATUSES | _SUCCESSFUL_APPLICATION_STATUSES)
            or _has_successful_application(db, user.id, row)
        ):
            raise HTTPException(
                status_code=409,
                detail="Queued, applying, or applied jobs cannot be dismissed",
            )
        values.update(
            review_status=_DISMISSED_JOB_STATUS,
            user_decision="dismiss",
            user_override=False,
        )
    elif values.get("user_decision") == "clear":
        values.update(user_decision=None, user_override=False)
        if row.review_status == _DISMISSED_JOB_STATUS:
            values["review_status"] = "new"
    for key, value in values.items(): setattr(row, key, value)
    if values.get("user_override") is True or values.get("user_decision") == "apply_anyway":
        row.user_override = True
        row.user_decision = "apply_anyway"
        _refresh_dynamic_readiness(db, user.id, row)
        if row.automation_ready:
            row.recommendation_state = "recommended"
    db.commit(); db.refresh(row); return row


@router.post("/application-batches", response_model=ApplicationBatchRead, status_code=202)
def create_batch(payload: ApplicationBatchCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    # Every batch writer takes the owner lock first. This serializes normal
    # queues and retries across processes and keeps their lock order stable.
    _lock_user(db, user.id)
    resume_stmt = select(Resume).where(Resume.user_id == user.id)
    if payload.resume_id is not None:
        resume_stmt = resume_stmt.where(Resume.id == payload.resume_id)
    else:
        resume_stmt = resume_stmt.where(Resume.is_active.is_(True))
    resume = db.scalar(resume_stmt.order_by(Resume.created_at.desc()).limit(1))
    if not resume: raise HTTPException(status_code=400, detail="Active resume not found")
    if not resume.is_active:
        raise HTTPException(status_code=409, detail="Activate the selected resume before applying")
    if not Path(resume.storage_path).is_file():
        raise HTTPException(status_code=409, detail="The active resume file is missing")
    ids = set(payload.job_ids)
    jobs = db.scalars(
        select(JobMatch)
        .where(JobMatch.user_id == user.id, JobMatch.id.in_(ids))
        .order_by(JobMatch.id)
        .with_for_update()
    ).all()
    if len(jobs) != len(ids): raise HTTPException(status_code=400, detail="One or more jobs were not found")
    max_selected = max(1, int(os.getenv("JOB_APPLY_MAX_APPLICATIONS_PER_BATCH", "100")))
    if len(jobs) > max_selected:
        raise HTTPException(status_code=400, detail=f"A batch is limited to {max_selected} jobs")
    active_job_ids = set(
        db.scalars(
            select(ApplicationBatchItem.job_match_id)
            .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
            .where(
                ApplicationBatch.user_id == user.id,
                ApplicationBatchItem.job_match_id.in_(ids),
                ApplicationBatch.status.in_(_ACTIVE_APPLICATION_STATUSES),
                ApplicationBatchItem.status.in_(_ACTIVE_APPLICATION_STATUSES),
            )
        ).all()
    )
    if active_job_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "One or more jobs are already queued or applying",
                "job_ids": sorted(active_job_ids),
            },
        )
    successful_job_ids = [
        job.id for job in jobs if _has_successful_application(db, user.id, job)
    ]
    if successful_job_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "One or more jobs already have a confirmed application",
                "job_ids": successful_job_ids,
            },
        )
    dismissed_job_ids = [
        job.id for job in jobs if job.review_status == _DISMISSED_JOB_STATUS
    ]
    if dismissed_job_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Restore dismissed jobs before queueing them",
                "job_ids": dismissed_job_ids,
            },
        )
    blockers_by_job = {
        job.id: _refresh_dynamic_readiness(db, user.id, job)
        for job in jobs
    }
    disconnected = sorted({job.platform for job in jobs if not has_state(job.platform)})
    if disconnected:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Connect the required job platforms before applying",
                "platforms": disconnected,
            },
        )
    approvals: list[JobMatch] = []
    blocked_reasons: dict[int, list[str]] = {}
    for job in jobs:
        reasons = list(blockers_by_job[job.id])
        if job.apply_mode != "auto" and not reasons:
            reasons.append("manual_application_required")
        if not _valid_web_url(job.source_url) and "missing_or_invalid_url" not in reasons:
            reasons.append("missing_or_invalid_url")
        if not job.automation_ready and not reasons:
            reasons.append("not_automation_ready")

        approvable_review = (
            payload.approve_needs_review
            and job.recommendation_state == "needs_review"
            and job.apply_mode == "auto"
            and _valid_web_url(job.source_url)
            and job.automation_ready
            and not reasons
        )
        if approvable_review:
            approvals.append(job)
        elif not (job.recommendation_state == "recommended" or job.user_override):
            if (
                job.recommendation_state == "needs_review"
                and not payload.approve_needs_review
            ):
                reasons.append("needs_review_approval_required")
            elif job.recommendation_state != "needs_review":
                reasons.append("manual_or_excluded_recommendation")

        if reasons:
            blocked_reasons[job.id] = list(dict.fromkeys(reasons))

    if blocked_reasons:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "One or more jobs cannot be queued",
                "job_ids": sorted(blocked_reasons),
                "reasons": {
                    str(job_id): reasons
                    for job_id, reasons in blocked_reasons.items()
                },
            },
        )

    # Approval is written only after every selected job passes validation, so
    # the user's review decision and batch creation commit atomically.
    for job in approvals:
        job.user_override = True
        job.user_decision = "apply_anyway"
        job.recommendation_state = "recommended"
    batch = ApplicationBatch(user_id=user.id, resume_id=resume.id, headless=payload.headless,
                             total_count=len(jobs), status="queued")
    db.add(batch); db.flush()
    db.add_all([ApplicationBatchItem(batch_id=batch.id, job_match_id=job.id) for job in jobs])
    reviewed_answer_rows = db.scalars(
        select(ApplicationFormAnswer)
        .where(
            ApplicationFormAnswer.user_id == user.id,
            ApplicationFormAnswer.review_status.in_(("approved", "corrected")),
        )
        .order_by(
            ApplicationFormAnswer.reviewed_at.desc(),
            ApplicationFormAnswer.updated_at.desc(),
            ApplicationFormAnswer.id.desc(),
        )
    ).all()
    enqueue(
        db,
        user.id,
        "apply_batch",
        {
            "user_id": user.id,
            "batch_id": batch.id,
            "jobs": [_job_payload(job) for job in jobs],
            "max_applications": len(jobs),
            "max_per_company": int(os.getenv("JOB_APPLY_MAX_PER_COMPANY", "10")),
            "company_window_days": int(os.getenv("JOB_APPLY_COMPANY_WINDOW_DAYS", "1")),
            "form_answer_rules": build_reviewed_form_answer_rules(
                reviewed_answer_rows
            ),
            "resume_path": resume.storage_path,
            "headless": payload.headless,
        },
    )
    for job in jobs: job.review_status = "queued"
    db.commit(); db.refresh(batch); return batch


@router.get("/application-batches", response_model=ApplicationBatchPage)
def list_batches(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=500, deprecated=True),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    size = _effective_page_size(page_size, limit)
    where = ApplicationBatch.user_id == user.id
    total = int(db.scalar(select(func.count(ApplicationBatch.id)).where(where)) or 0)
    rows = db.scalars(
        select(ApplicationBatch)
        .where(where)
        .order_by(ApplicationBatch.created_at.desc(), ApplicationBatch.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    aggregate = db.execute(
        select(
            func.coalesce(func.sum(ApplicationBatch.total_count), 0),
            func.coalesce(func.sum(ApplicationBatch.successful_count), 0),
            func.coalesce(func.sum(ApplicationBatch.attention_count), 0),
            func.coalesce(func.sum(ApplicationBatch.failed_count), 0),
            func.coalesce(
                func.sum(
                    ApplicationBatch.total_count - ApplicationBatch.completed_count
                ),
                0,
            ),
        ).where(where)
    ).one()
    active_count = int(
        db.scalar(
            select(func.count(ApplicationBatch.id)).where(
                where,
                ApplicationBatch.status.in_(("queued", "running", "applying")),
            )
        )
        or 0
    )
    payload = _page_payload(rows, total, page, size)
    payload["summary"] = {
        "total_count": int(aggregate[0]),
        "successful_count": int(aggregate[1]),
        "attention_count": int(aggregate[2]),
        "failed_count": int(aggregate[3]),
        "active_count": active_count,
        "remaining_count": max(0, int(aggregate[4])),
    }
    return payload


@router.get(
    "/application-batches/activity",
    response_model=ApplicationBatchActivityRead,
)
def application_batch_activity(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Return a polling snapshot of the user's current application work."""
    queued_batch_count = int(
        db.scalar(
            select(func.count(ApplicationBatch.id)).where(
                ApplicationBatch.user_id == user.id,
                ApplicationBatch.status == "queued",
            )
        )
        or 0
    )
    active_batch = db.scalar(
        select(ApplicationBatch)
        .where(
            ApplicationBatch.user_id == user.id,
            ApplicationBatch.status.in_(_ACTIVE_APPLICATION_STATUSES),
        )
        .order_by(
            case(
                (ApplicationBatch.status.in_(("running", "applying")), 0),
                else_=1,
            ),
            ApplicationBatch.created_at.asc(),
            ApplicationBatch.id.asc(),
        )
        .limit(1)
    )
    if active_batch is None:
        return {
            "batch": None,
            "current": None,
            "queued_batch_count": queued_batch_count,
        }

    batch_payload = ApplicationBatchRead.model_validate(active_batch).model_dump()
    batch_payload["pending_count"] = max(
        0,
        int(active_batch.total_count) - int(active_batch.completed_count),
    )
    current = None
    if active_batch.status in {"running", "applying"}:
        event_row = db.execute(
            select(ApplicationEvent, ApplicationBatchItem, JobMatch)
            .join(
                ApplicationBatchItem,
                ApplicationBatchItem.id == ApplicationEvent.batch_item_id,
            )
            .join(JobMatch, JobMatch.id == ApplicationBatchItem.job_match_id)
            .where(
                ApplicationBatchItem.batch_id == active_batch.id,
                ApplicationEvent.status == "applying",
            )
            .order_by(
                ApplicationEvent.created_at.desc(),
                ApplicationEvent.id.desc(),
            )
            .limit(1)
        ).one_or_none()
        if (
            event_row is not None
            and event_row[1].status in _ACTIVE_APPLICATION_STATUSES
        ):
            event, item, job = event_row
            details = dict(event.event_data or {})
            position = max(1, int(details.get("position") or 1))
            total = max(
                position,
                int(details.get("total") or active_batch.total_count or 1),
            )
            current = {
                "event_id": event.id,
                "batch_item_id": item.id,
                "job_id": job.id,
                "status": event.status,
                "message": event.message,
                "platform": str(details.get("platform") or job.platform),
                "title": str(details.get("title") or job.title),
                "company": str(details.get("company") or job.company),
                "location": details.get("location") or job.location,
                "apply_url": str(details.get("apply_url") or job.source_url),
                "position": position,
                "total": total,
                "started_at": event.created_at,
            }
    return {
        "batch": batch_payload,
        "current": current,
        "queued_batch_count": queued_batch_count,
    }


@router.get(
    "/application-batches/{batch_id}/preview",
    responses={
        200: {"content": {"image/jpeg": {}}},
        204: {"description": "No preview frame is available yet"},
        404: {"description": "Application batch not found"},
    },
)
def application_batch_preview(
    batch_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Return the latest browser viewport for an owner-authenticated batch."""
    owned = db.scalar(
        select(ApplicationBatch.id).where(
            ApplicationBatch.id == batch_id,
            ApplicationBatch.user_id == user.id,
        )
    )
    if owned is None:
        raise HTTPException(status_code=404, detail="Application batch not found")
    preview = read_application_preview(batch_id)
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
    }
    if preview is None:
        return Response(status_code=204, headers=headers)
    captured_at = datetime.fromtimestamp(
        preview.updated_at_ns / 1_000_000_000,
        tz=timezone.utc,
    ).isoformat()
    headers["X-Preview-Captured-At"] = captured_at
    return Response(
        content=preview.content,
        media_type="image/jpeg",
        headers=headers,
    )


def _application_history_rows(db: Session, user_id: int) -> list[dict]:
    legacy = (
        db.scalars(select(LegacyApplication).order_by(LegacyApplication.applied_at.desc())).all()
        if inspect(db.get_bind()).has_table("applications")
        else []
    )
    batch_rows = db.execute(
        select(ApplicationBatchItem, JobMatch, Resume)
        .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
        .join(JobMatch, JobMatch.id == ApplicationBatchItem.job_match_id)
        .join(Resume, Resume.id == ApplicationBatch.resume_id)
        .where(ApplicationBatch.user_id == user_id)
        .order_by(ApplicationBatchItem.created_at.desc())
    ).all()
    batch_output = [
        {
            "id": f"batch-{item.id}",
            "job_id": job.id,
            "job_title": job.title,
            "company": job.company,
            "platform": job.platform,
            "apply_url": job.external_apply_url or job.source_url,
            "status": "applied" if item.status == "confirmed" else item.status,
            "applied_at": item.finished_at,
            "submitted_at": item.finished_at,
            "confirmation": item.confirmation,
            "error": item.error,
            "match_score": float(job.match_score or 0),
            "resume_filename": resume.original_filename,
            "source": "batch",
            "_raw_status": item.status,
        }
        for item, job, resume in batch_rows
    ]
    # tools.apply also writes actual browser attempts to the legacy table. Keep
    # the richer batch audit record and suppress only that same-attempt copy.
    batch_attempt_urls = {
        canonical_job_url(str(item["apply_url"]))
        for item in batch_output
        if item["_raw_status"]
        in {"confirmed", "applied", "failed", "needs_attention", "manual_required"}
        and item.get("apply_url")
    }
    rows = [
        {
            "id": f"legacy-{row.id}",
            "job_title": row.job_title,
            "company": row.company,
            "platform": row.platform,
            "apply_url": row.apply_url,
            "status": (
                "applied"
                if row.status in {"confirmed", "submitted", "manual_applied"}
                else row.status
            ),
            "applied_at": row.applied_at,
            "submitted_at": row.applied_at,
            "confirmation": row.confirmation,
            "match_score": float(row.match_score) if row.match_score is not None else None,
            "source": "legacy",
        }
        for row in legacy
        if canonical_job_url(row.apply_url) not in batch_attempt_urls
    ]
    for item in batch_output:
        item.pop("_raw_status", None)
    rows.extend(batch_output)
    rows.sort(
        key=lambda item: (
            item.get("submitted_at") or datetime.min,
            str(item.get("id") or ""),
        ),
        reverse=True,
    )
    return rows


@router.get(
    "/form-answers",
    response_model=PaginatedResponse[FormAnswerRead],
)
def list_form_answers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    platform: str | None = Query(default=None, max_length=64),
    application_outcome: str | None = Query(default=None, max_length=32),
    review_status: str | None = Query(default=None, max_length=32),
    job_id: int | None = Query(default=None, ge=1),
    q: str | None = Query(default=None, max_length=255),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    conditions = [ApplicationFormAnswer.user_id == user.id]
    if platform:
        conditions.append(
            ApplicationFormAnswer.platform == platform.strip().lower()
        )
    if application_outcome:
        conditions.append(
            ApplicationFormAnswer.application_outcome
            == application_outcome.strip().lower()
        )
    if review_status:
        conditions.append(
            ApplicationFormAnswer.review_status == review_status.strip().lower()
        )
    if job_id is not None:
        conditions.append(ApplicationFormAnswer.job_match_id == job_id)
    if q and (normalized_query := normalize_form_question(q)):
        conditions.append(
            ApplicationFormAnswer.normalized_question.contains(normalized_query)
        )
    total = int(
        db.scalar(
            select(func.count(ApplicationFormAnswer.id)).where(*conditions)
        )
        or 0
    )
    rows = db.execute(
        select(ApplicationFormAnswer, JobMatch)
        .outerjoin(
            JobMatch,
            (JobMatch.id == ApplicationFormAnswer.job_match_id)
            & (JobMatch.user_id == user.id),
        )
        .where(*conditions)
        .order_by(
            ApplicationFormAnswer.created_at.desc(),
            ApplicationFormAnswer.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items: list[FormAnswerRead] = []
    for answer, job in rows:
        item = FormAnswerRead.model_validate(answer)
        item.reuse_eligible = is_reusable_form_question(answer.question)
        if job is not None:
            item.job_title = job.title
            item.company = job.company
            item.job_url = job.source_url
        items.append(item)
    return _page_payload(items, total, page, page_size)


@router.patch(
    "/form-answers/{answer_id}",
    response_model=FormAnswerRead,
)
def review_form_answer(
    answer_id: int,
    payload: FormAnswerReviewUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    row = db.scalar(
        select(ApplicationFormAnswer)
        .where(
            ApplicationFormAnswer.id == answer_id,
            ApplicationFormAnswer.user_id == user.id,
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Form answer not found")
    row.review_status = payload.review_status
    row.corrected_answer = (
        str(payload.corrected_answer).strip()
        if payload.corrected_answer is not None
        else None
    ) or None
    row.review_notes = (
        str(payload.review_notes).strip()
        if payload.review_notes is not None
        else None
    ) or None
    row.reviewed_at = (
        None if payload.review_status == "unreviewed" else utc_now()
    )
    db.commit()
    db.refresh(row)
    item = FormAnswerRead.model_validate(row)
    item.reuse_eligible = is_reusable_form_question(row.question)
    job = db.get(JobMatch, row.job_match_id)
    if job is not None and job.user_id == user.id:
        item.job_title = job.title
        item.company = job.company
        item.job_url = job.source_url
    return item


@router.get(
    "/applications/history",
    response_model=PaginatedResponse[ApplicationHistoryRead],
)
def legacy_applications(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=500, deprecated=True),
    status: str | None = Query(default=None, max_length=32),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    size = _effective_page_size(page_size, limit)
    rows = _application_history_rows(db, user.id)
    if status and status != "all":
        rows = [item for item in rows if item.get("status") == status]
    start = (page - 1) * size
    return _page_payload(rows[start:start + size], len(rows), page, size)


def _retry_source(
    application_id: str,
    user_id: int,
    db: Session,
) -> tuple[str, int, int | None]:
    """Return ``(status, job_match_id, batch_item_id)`` for a history row."""
    prefix, separator, raw_id = application_id.partition("-")
    if not separator or not raw_id.isdigit() or int(raw_id) <= 0:
        raise HTTPException(status_code=404, detail="Application attempt not found")
    row_id = int(raw_id)

    if prefix == "batch":
        row = db.execute(
            select(ApplicationBatchItem.status, ApplicationBatchItem.job_match_id)
            .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
            .where(
                ApplicationBatchItem.id == row_id,
                ApplicationBatch.user_id == user_id,
            )
            .with_for_update()
        ).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Application attempt not found")
        return _normalized_application_status(row.status), int(row.job_match_id), row_id

    if prefix != "legacy" or not inspect(db.get_bind()).has_table("applications"):
        raise HTTPException(status_code=404, detail="Application attempt not found")
    legacy = db.scalar(
        select(LegacyApplication)
        .where(LegacyApplication.id == row_id)
        .with_for_update()
    )
    if legacy is None:
        raise HTTPException(status_code=404, detail="Application attempt not found")
    normalized_url = canonical_job_url(legacy.apply_url)
    if not normalized_url:
        raise HTTPException(
            status_code=409,
            detail="The original application has no reusable job URL",
        )
    digest = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()
    job_id = db.scalar(
        select(JobMatch.id).where(
            JobMatch.user_id == user_id,
            JobMatch.url_hash == digest,
        )
    )
    if job_id is None:
        import_legacy_jobs(db, user_id)
        job_id = db.scalar(
            select(JobMatch.id).where(
                JobMatch.user_id == user_id,
                JobMatch.url_hash == digest,
            )
        )
    if job_id is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "The original job is not in the opportunity inbox. "
                "Save or search for the job before retrying it."
            ),
        )
    return _normalized_application_status(legacy.status), int(job_id), None


@router.post(
    "/applications/{application_id}/retry",
    response_model=ApplicationBatchRead,
    status_code=202,
)
def retry_application(
    application_id: str,
    payload: ApplicationRetryRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    # Match create_batch's lock order before locking the source attempt.
    _lock_user(db, user.id)
    status, job_id, source_batch_item_id = _retry_source(
        application_id,
        user.id,
        db,
    )
    if status not in _RETRYABLE_APPLICATION_STATUSES:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Only failed or attention-required attempts can be retried",
                "status": status or "unknown",
            },
        )
    if status == "needs_attention" and not payload.acknowledge_uncertain:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    "This attempt may have been submitted. Confirm that you "
                    "understand the duplicate-application risk before retrying."
                ),
                "requires_acknowledgement": True,
            },
        )

    job = db.scalar(
        select(JobMatch)
        .where(JobMatch.id == job_id, JobMatch.user_id == user.id)
        .with_for_update()
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Original job not found")
    if job.review_status in {"applied", "manual_applied"} or _has_successful_application(
        db, user.id, job
    ):
        raise HTTPException(
            status_code=409,
            detail="This job already has a confirmed application",
        )

    batch = create_batch(
        ApplicationBatchCreate(job_ids=[job.id], headless=True),
        user=user,
        db=db,
    )
    if source_batch_item_id is not None:
        db.add(
            ApplicationEvent(
                batch_item_id=source_batch_item_id,
                status="retry_queued",
                message=f"Retry queued in batch #{batch.id}",
                event_data={
                    "retry_batch_id": batch.id,
                    "retry_application_id": application_id,
                },
            )
        )
        db.commit()
    return batch


@router.get("/dashboard")
def dashboard(user: User = Depends(current_user), db: Session = Depends(get_db)):
    profile = load_full_profile(db, user.id)
    fields = [] if profile is None else [
        profile.headline,
        profile.location,
        profile.summary,
        profile.target_roles,
        profile.skills,
        profile.work_experiences,
        profile.educations,
    ]
    completeness = round(sum(bool(value) for value in fields) / max(len(fields), 1) * 100)
    connected = int(db.scalar(select(func.count(PlatformConnection.id)).where(
        PlatformConnection.user_id == user.id,
        PlatformConnection.status == "connected",
    )) or 0)
    def job_count(*conditions) -> int:
        return int(db.scalar(select(func.count(JobMatch.id)).where(JobMatch.user_id == user.id, *conditions)) or 0)
    active_resume = db.scalar(select(Resume).where(
        Resume.user_id == user.id,
        Resume.is_active.is_(True),
    ).order_by(Resume.created_at.desc()).limit(1))
    batches = db.scalars(select(ApplicationBatch).where(ApplicationBatch.user_id == user.id)).all()
    legacy_success = (
        db.scalars(
            select(LegacyApplication).where(
                LegacyApplication.status.in_(("applied", "submitted", "confirmed", "manual_applied"))
            )
        ).all()
        if inspect(db.get_bind()).has_table("applications")
        else []
    )
    batch_success = db.execute(
        select(ApplicationBatchItem, JobMatch)
        .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
        .join(JobMatch, JobMatch.id == ApplicationBatchItem.job_match_id)
        .where(
            ApplicationBatch.user_id == user.id,
            ApplicationBatchItem.status.in_(("confirmed", "applied")),
        )
    ).all()
    applied_urls = {
        canonical_job_url(row.apply_url) for row in legacy_success if row.apply_url
    }
    applied_urls.update(
        canonical_job_url(job.source_url)
        for _item, job in batch_success
        if job.source_url
    )
    recent_jobs = db.scalars(select(JobMatch).where(JobMatch.user_id == user.id).order_by(
        JobMatch.last_seen_at.desc()
    ).limit(6)).all()
    active_searches = db.scalars(select(SearchRun).where(
        SearchRun.user_id == user.id,
        SearchRun.status.in_(("queued", "running")),
    ).order_by(SearchRun.created_at.desc()).limit(10)).all()
    return {
        "profile_completeness": completeness,
        "connected_platforms": connected,
        "strong_matches": job_count(JobMatch.recommendation_state == "recommended"),
        "manual_required": job_count(JobMatch.recommendation_state == "manual_required"),
        "queued": job_count(JobMatch.review_status.in_(("queued", "applying"))),
        "applied": len(applied_urls),
        "needs_attention": sum(batch.attention_count for batch in batches),
        "active_resume": ResumeRead.model_validate(active_resume).model_dump(mode="json") if active_resume else None,
        "recent_jobs": [JobRead.model_validate(job).model_dump(mode="json") for job in recent_jobs],
        "recent_applications": _application_history_rows(db, user.id)[:4],
        "active_searches": [SearchRunRead.model_validate(run).model_dump(mode="json") for run in active_searches],
    }


@router.get("/tasks/{task_id}", response_model=TaskRead)
def get_task(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(AutomationTask).where(AutomationTask.id == task_id, AutomationTask.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Task not found")
    return row
