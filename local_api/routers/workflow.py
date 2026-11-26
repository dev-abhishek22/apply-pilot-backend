from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from automation.pipeline import canonical_job_url
from tools.session import SUPPORTED_PLATFORMS
from ..database import get_db
from ..deps import current_user
from ..models import ApplicationBatch, ApplicationBatchItem, AutomationTask, JobMatch, LegacyApplication, LegacyJob, PlatformConnection, Resume, SearchRun, User
from ..schemas import ApplicationBatchCreate, ApplicationBatchRead, JobImportRequest, JobRead, JobUpdate, ResumeRead, SearchRunCreate, SearchRunRead, TaskRead
from ..services import candidate_snapshot, load_full_profile
from .connections import has_state


router = APIRouter(prefix="/v1", tags=["workflow"])
_DYNAMIC_BLOCKERS = {"missing_active_resume", "platform_not_connected"}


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


@router.post("/search-runs", response_model=SearchRunRead, status_code=202)
def create_search(payload: SearchRunCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    invalid = sorted(set(payload.platforms) - set(SUPPORTED_PLATFORMS))
    if invalid: raise HTTPException(status_code=400, detail=f"Unsupported platforms: {', '.join(invalid)}")
    run = SearchRun(user_id=user.id, **payload.model_dump()); db.add(run); db.flush()
    enqueue(
        db,
        user.id,
        "search_jobs",
        {
            "user_id": user.id,
            "search_run_id": run.id,
            "candidate": candidate_snapshot(db, user.id, max_days_old=payload.max_age_days),
            "keywords": list(payload.keywords),
            "location": payload.location,
            "platforms": list(payload.platforms),
            "days": payload.max_age_days,
            "remote": payload.remote,
            "fetch_linkedin_descriptions": True,
        },
    )
    db.commit(); db.refresh(run); return run


@router.get("/search-runs", response_model=list[SearchRunRead])
def list_searches(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(SearchRun).where(SearchRun.user_id == user.id).order_by(SearchRun.created_at.desc())).all()


@router.get("/search-runs/{run_id}", response_model=SearchRunRead)
def get_search(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(SearchRun).where(SearchRun.id == run_id, SearchRun.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Search run not found")
    return row


@router.get("/jobs", response_model=list[JobRead])
def list_jobs(recommendation: str | None = None, review_status: str | None = None,
              platform: str | None = None, min_score: float = Query(default=0, ge=0, le=1),
              limit: int = Query(default=100, ge=1, le=500),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    import_legacy_jobs(db, user.id); db.commit()
    stmt = select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.match_score >= min_score)
    if recommendation: stmt = stmt.where(JobMatch.recommendation_state == recommendation)
    if review_status: stmt = stmt.where(JobMatch.review_status == review_status)
    if platform: stmt = stmt.where(JobMatch.platform == platform)
    rows = db.scalars(
        stmt.order_by(JobMatch.match_score.desc(), JobMatch.last_seen_at.desc()).limit(limit)
    ).all()
    for row in rows:
        _refresh_dynamic_readiness(db, user.id, row)
    db.commit()
    return rows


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
    if values.get("user_decision") == "clear": values.update(user_decision=None, user_override=False)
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
    jobs = db.scalars(select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.id.in_(ids))).all()
    if len(jobs) != len(ids): raise HTTPException(status_code=400, detail="One or more jobs were not found")
    max_selected = max(1, int(os.getenv("JOB_APPLY_MAX_APPLICATIONS_PER_BATCH", "100")))
    if len(jobs) > max_selected:
        raise HTTPException(status_code=400, detail=f"A batch is limited to {max_selected} jobs")
    for job in jobs:
        _refresh_dynamic_readiness(db, user.id, job)
    disconnected = sorted({job.platform for job in jobs if not has_state(job.platform)})
    if disconnected:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Connect the required job platforms before applying",
                "platforms": disconnected,
            },
        )
    blocked = [
        job.id
        for job in jobs
        if (
            job.apply_mode == "external"
            or not _valid_web_url(job.source_url)
            or not job.automation_ready
            or not (job.recommendation_state == "recommended" or job.user_override)
        )
    ]
    if blocked: raise HTTPException(status_code=409, detail={"message": "Jobs require review or manual apply", "job_ids": blocked})
    batch = ApplicationBatch(user_id=user.id, resume_id=resume.id, headless=payload.headless,
                             total_count=len(jobs), status="queued")
    db.add(batch); db.flush()
    db.add_all([ApplicationBatchItem(batch_id=batch.id, job_match_id=job.id) for job in jobs])
    enqueue(
        db,
        user.id,
        "apply_batch",
        {
            "user_id": user.id,
            "batch_id": batch.id,
            "jobs": [_job_payload(job) for job in jobs],
            "max_applications": len(jobs),
            "max_per_company": int(os.getenv("JOB_APPLY_MAX_PER_COMPANY", "2")),
            "company_window_days": int(os.getenv("JOB_APPLY_COMPANY_WINDOW_DAYS", "1")),
            "resume_path": resume.storage_path,
            "headless": payload.headless,
        },
    )
    for job in jobs: job.review_status = "queued"
    db.commit(); db.refresh(batch); return batch


@router.get("/application-batches", response_model=list[ApplicationBatchRead])
def list_batches(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(ApplicationBatch).where(ApplicationBatch.user_id == user.id).order_by(ApplicationBatch.created_at.desc())).all()


@router.get("/applications/history")
def legacy_applications(limit: int = Query(default=100, ge=1, le=500), user: User = Depends(current_user), db: Session = Depends(get_db)):
    legacy = (
        db.scalars(select(LegacyApplication).order_by(LegacyApplication.applied_at.desc()).limit(limit)).all()
        if inspect(db.get_bind()).has_table("applications")
        else []
    )
    batch_rows = db.execute(
        select(ApplicationBatchItem, JobMatch, Resume)
        .join(ApplicationBatch, ApplicationBatch.id == ApplicationBatchItem.batch_id)
        .join(JobMatch, JobMatch.id == ApplicationBatchItem.job_match_id)
        .join(Resume, Resume.id == ApplicationBatch.resume_id)
        .where(ApplicationBatch.user_id == user.id)
        .order_by(ApplicationBatchItem.created_at.desc())
        .limit(limit)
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
            "status": row.status,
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
    rows.sort(key=lambda item: item.get("submitted_at") or datetime.min, reverse=True)
    return rows[:limit]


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
        "recent_applications": legacy_applications(limit=4, user=user, db=db),
        "active_searches": [SearchRunRead.model_validate(run).model_dump(mode="json") for run in active_searches],
    }


@router.get("/tasks/{task_id}", response_model=TaskRead)
def get_task(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.scalar(select(AutomationTask).where(AutomationTask.id == task_id, AutomationTask.user_id == user.id))
    if not row: raise HTTPException(status_code=404, detail="Task not found")
    return row
