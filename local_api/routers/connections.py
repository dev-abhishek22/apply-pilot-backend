from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import APP_DIR, SESSIONS_DIR
from tools.session import PERSISTENT_PROFILE_PLATFORMS, SUPPORTED_PLATFORMS
from ..database import get_db
from ..deps import current_user
from ..models import AutomationTask, PlatformConnection, User, utc_now
from ..schemas import ConnectionRead, TaskRead


router = APIRouter(prefix="/v1/connections", tags=["connections"])


def session_path(platform: str) -> Path:
    return APP_DIR / "browser-profiles" / platform if platform in PERSISTENT_PROFILE_PLATFORMS else SESSIONS_DIR / f"{platform}.json"


def has_state(platform: str) -> bool:
    path = session_path(platform)
    return bool(path.is_dir() and any(path.iterdir())) if path.is_dir() else path.is_file()


def sync(db: Session, user_id: int, platform: str) -> PlatformConnection:
    row = db.scalar(select(PlatformConnection).where(PlatformConnection.user_id == user_id, PlatformConnection.platform == platform))
    if not row: row = PlatformConnection(user_id=user_id, platform=platform); db.add(row)
    if has_state(platform):
        row.status = "connected"
    elif row.status not in {"connecting", "needs_attention", "error"}:
        row.status = "not_connected"
    row.session_path = str(session_path(platform)) if row.status == "connected" else None
    row.capabilities = {"search": True, "auto_apply": True}; row.last_verified_at = utc_now(); db.flush(); return row


@router.get("", response_model=list[ConnectionRead])
def list_connections(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = [sync(db, user.id, platform) for platform in SUPPORTED_PLATFORMS]; db.commit(); return rows


@router.post("/{platform}/verify", response_model=ConnectionRead)
def verify(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS: raise HTTPException(status_code=404, detail="Unsupported platform")
    row = sync(db, user.id, platform); db.commit(); db.refresh(row); return row


@router.post("/{platform}/begin", response_model=TaskRead, status_code=202)
def begin(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS: raise HTTPException(status_code=404, detail="Unsupported platform")
    row = db.scalar(select(PlatformConnection).where(PlatformConnection.user_id == user.id, PlatformConnection.platform == platform))
    if row is None:
        row = PlatformConnection(user_id=user.id, platform=platform)
        db.add(row)
    row.status = "connecting"; row.last_error = None
    task = AutomationTask(
        user_id=user.id,
        task_type="connect_platform",
        payload={"user_id": user.id, "platform": platform, "visible": True},
    )
    db.add(task); db.commit(); db.refresh(task); return task


@router.post("/{platform}/disconnect", response_model=ConnectionRead)
def disconnect(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS: raise HTTPException(status_code=404, detail="Unsupported platform")
    path = session_path(platform)
    if path.is_dir(): shutil.rmtree(path)
    else: path.unlink(missing_ok=True)
    row = sync(db, user.id, platform); db.commit(); db.refresh(row); return row
