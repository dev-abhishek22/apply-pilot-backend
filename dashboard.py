#!/usr/bin/env python3
"""Local review dashboard for discovered jobs and application history."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from tools.tracker import (
    get_application_summary,
    get_applications,
    get_job_stats,
    get_saved_job,
    list_saved_jobs,
    mark_job_manual_applied,
    update_saved_job,
)


BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_DIR = BASE_DIR / "dashboard"
LEGACY_DASHBOARD_PORT = int(
    os.getenv("JOB_APPLY_LEGACY_DASHBOARD_PORT", "8788")
)
ALLOWED_STATUSES = {
    "new",
    "saved",
    "queued",
    "manual_required",
    "applied",
    "manual_applied",
    "dismissed",
    "expired",
    "failed",
}

app = FastAPI(
    title="Job Apply Dashboard",
    description="Local-only dashboard for reviewing matched jobs.",
    version="1.0.0",
)
app.mount(
    "/static",
    StaticFiles(directory=str(DASHBOARD_DIR / "static")),
    name="static",
)
templates = Jinja2Templates(directory=str(DASHBOARD_DIR / "templates"))


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


class JobUpdate(BaseModel):
    status: str | None = None
    notes: str | None = Field(default=None, max_length=10_000)


def _safe_url(value: Any) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return value.strip()


def _public_job(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if job is None:
        return None
    public = dict(job)
    for key in ("source_url", "external_apply_url", "apply_url", "job_url"):
        if key in public:
            public[key] = _safe_url(public[key])
    return public


def _normalize_job_page(result: Any, page: int, page_size: int) -> dict[str, Any]:
    if isinstance(result, list):
        items = result
        total = len(items)
    elif isinstance(result, dict):
        items = result.get("jobs", result.get("items", []))
        total = int(result.get("total", len(items)))
        page = int(result.get("page", page))
        page_size = int(result.get("page_size", page_size))
    else:
        items, total = [], 0
    return {
        "items": [_public_job(dict(item)) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"title": "Job Apply Dashboard"},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/stats")
def api_stats() -> dict[str, Any]:
    stats = dict(get_job_stats())
    applications = get_application_summary(days=30)
    stats["applications"] = applications
    successful_attempts = sum(
        int(applications.get("by_status", {}).get(status, 0))
        for status in ("applied", "submitted", "confirmed")
    )
    # Manual dashboard completions do not create an automatic-attempt row, so
    # add them separately while automatic jobs remain counted from history.
    stats["applied_recent"] = successful_attempts + int(
        stats.get("by_status", {}).get("manual_applied", 0)
    )
    return stats


@app.get("/api/jobs")
def api_jobs(
    status: str | None = None,
    platform: str | None = None,
    min_score: float = Query(default=0.0, ge=0.0, le=1.0),
    q: str | None = Query(default=None, max_length=200),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    if status and status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported job status")
    result = list_saved_jobs(
        status=status,
        platform=platform,
        min_score=min_score,
        query=q,
        page=page,
        page_size=page_size,
    )
    return _normalize_job_page(result, page, page_size)


@app.get("/api/jobs/{job_id}")
def api_job(job_id: int) -> dict[str, Any]:
    job = _public_job(get_saved_job(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.patch("/api/jobs/{job_id}")
def api_update_job(job_id: int, payload: JobUpdate) -> dict[str, Any]:
    if payload.status is not None and payload.status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported job status")
    if payload.status is None and payload.notes is None:
        raise HTTPException(status_code=400, detail="Nothing to update")
    update_saved_job(job_id, status=payload.status, notes=payload.notes)
    job = _public_job(get_saved_job(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/api/jobs/{job_id}/mark-applied")
def api_mark_applied(job_id: int) -> dict[str, Any]:
    mark_job_manual_applied(job_id)
    job = _public_job(get_saved_job(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/api/applications")
def api_applications(days: int = Query(default=30, ge=1, le=365)) -> dict[str, Any]:
    applications = get_applications(days=days)
    safe = []
    for item in applications:
        row = dict(item)
        for key in ("apply_url", "job_url"):
            if key in row:
                row[key] = _safe_url(row[key])
        safe.append(row)
    return {"items": safe, "total": len(safe), "days": days}


def main() -> None:
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=LEGACY_DASHBOARD_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
