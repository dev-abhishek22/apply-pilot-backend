from __future__ import annotations

import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import APP_DIR, SESSIONS_DIR, load_config
from tools.session import PERSISTENT_PROFILE_PLATFORMS, SUPPORTED_PLATFORMS
from ..database import get_db
from ..deps import current_user
from ..models import AutomationTask, PlatformConnection, User, utc_now
from ..schemas import ConnectionRead, TaskRead


router = APIRouter(prefix="/v1/connections", tags=["connections"])
DEFAULT_CAPABILITIES = {"search": True, "auto_apply": True}
ACCOUNT_ID_KEYS = ("email", "username", "user_id", "phone")
_CONNECTION_WRITE_LOCKS: dict[int, threading.RLock] = {}
_CONNECTION_WRITE_LOCKS_GUARD = threading.Lock()


@contextmanager
def serialize_connection_write(user_id: int) -> Iterator[None]:
    """Serialize a user's connection writes within this process.

    The database owner-row lock in :func:`get_or_create_connection` supplies
    the same guarantee across backend/worker processes.  This local lock also
    protects SQLite development/test databases, where ``FOR UPDATE`` is a
    no-op, and avoids unnecessary same-process lock contention in MySQL.
    """
    with _CONNECTION_WRITE_LOCKS_GUARD:
        lock = _CONNECTION_WRITE_LOCKS.setdefault(user_id, threading.RLock())
    with lock:
        yield


def session_path(platform: str) -> Path:
    return APP_DIR / "browser-profiles" / platform if platform in PERSISTENT_PROFILE_PLATFORMS else SESSIONS_DIR / f"{platform}.json"


def has_state(platform: str) -> bool:
    path = session_path(platform)
    return bool(path.is_dir() and any(path.iterdir())) if path.is_dir() else path.is_file()


def clear_session_state(platform: str) -> None:
    path = session_path(platform)
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def configured_account_label(platform: str) -> str | None:
    """Return a display-safe configured account identifier, never a secret.

    A platform-specific identifier is preferred because it is the best hint for
    the account that the saved browser session belongs to.  The profile email is
    only a fallback for platforms without their own configured identifier.
    """
    config = load_config()
    credentials = config.credentials.get(platform) or {}
    for key in ACCOUNT_ID_KEYS:
        value = str(credentials.get(key) or "").strip()
        if value:
            return value[:255]
    fallback = str(config.email or "").strip()
    return fallback[:255] or None


def get_or_create_connection(
    db: Session,
    user_id: int,
    platform: str,
) -> PlatformConnection:
    """Serialize connection writes for one owner before creating a row.

    The owner row is a stable lock target. This prevents concurrent verify,
    connect, or worker transactions from racing on ``uq_user_platform``.
    """
    owner_id = db.scalar(
        select(User.id).where(User.id == user_id).with_for_update()
    )
    if owner_id is None:
        raise ValueError("Connection owner does not exist")
    row = db.scalar(
        select(PlatformConnection).where(
            PlatformConnection.user_id == user_id,
            PlatformConnection.platform == platform,
        )
    )
    if row is None:
        row = PlatformConnection(user_id=user_id, platform=platform)
        db.add(row)
    return row


def connection_view(
    platform: str,
    row: PlatformConnection | None,
) -> ConnectionRead:
    """Build the current filesystem-backed state without writing on GET."""
    session_exists = has_state(platform)
    stored_status = row.status if row is not None else "not_connected"
    # A persistent browser profile is created as soon as its login window
    # opens. Its files therefore cannot prove that login has completed while
    # the durable connection workflow is still running. Keep the explicit
    # connecting state authoritative until the worker confirms the session.
    if stored_status in {"connecting", "needs_attention", "error", "expired"}:
        status = stored_status
    elif session_exists:
        status = "connected"
    else:
        status = "not_connected"
    account_label = (row.account_label if row is not None else None)
    if not account_label:
        account_label = configured_account_label(platform)
    return ConnectionRead(
        platform=platform,
        status=status,
        account_label=account_label,
        capabilities=(
            dict(row.capabilities)
            if row is not None and row.capabilities
            else dict(DEFAULT_CAPABILITIES)
        ),
        last_verified_at=row.last_verified_at if row is not None else None,
        expires_at=row.expires_at if row is not None else None,
        last_error=row.last_error if row is not None else None,
    )


def sync(db: Session, user_id: int, platform: str) -> PlatformConnection:
    row = get_or_create_connection(db, user_id, platform)
    if row.status == "connecting":
        # Browser/profile files may appear before interactive login completes.
        # Only the worker that owns the login task may promote this state.
        pass
    elif has_state(platform):
        row.status = "connected"
    elif row.status not in {"connecting", "needs_attention", "error"}:
        row.status = "not_connected"
    row.session_path = str(session_path(platform)) if row.status == "connected" else None
    row.capabilities = dict(DEFAULT_CAPABILITIES)
    row.last_verified_at = utc_now()
    # A configured identifier is only a fallback.  Never replace a label that
    # was already persisted for the browser session with a potentially
    # different account from config.
    row.account_label = row.account_label or configured_account_label(platform)
    return row


@router.get("", response_model=list[ConnectionRead])
def list_connections(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> list[ConnectionRead]:
    rows = db.scalars(
        select(PlatformConnection).where(PlatformConnection.user_id == user.id)
    ).all()
    by_platform = {row.platform: row for row in rows}
    return [
        connection_view(platform, by_platform.get(platform))
        for platform in SUPPORTED_PLATFORMS
    ]


@router.post("/{platform}/verify", response_model=ConnectionRead)
def verify(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=404, detail="Unsupported platform")
    with serialize_connection_write(user.id):
        row = sync(db, user.id, platform)
        db.commit()
        db.refresh(row)
        return row


@router.post("/{platform}/begin", response_model=TaskRead, status_code=202)
def begin(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=404, detail="Unsupported platform")
    with serialize_connection_write(user.id):
        row = get_or_create_connection(db, user.id, platform)
        row.status = "connecting"
        row.last_error = None
        row.capabilities = dict(DEFAULT_CAPABILITIES)
        row.account_label = row.account_label or configured_account_label(platform)

        # Repeated clicks must not open several login windows. The owner-row
        # lock acquired above makes this check-and-create atomic across API
        # processes, while the process lock covers SQLite development mode.
        active_tasks = db.scalars(
            select(AutomationTask)
            .where(
                AutomationTask.user_id == user.id,
                AutomationTask.task_type == "connect_platform",
                AutomationTask.status.in_(("queued", "running")),
            )
            .order_by(AutomationTask.id.asc())
        ).all()
        matching_tasks = [
            task
            for task in active_tasks
            if isinstance(task.payload, dict)
            and str(task.payload.get("platform") or "").strip().lower() == platform
        ]
        existing_task = next(
            (task for task in matching_tasks if task.status == "running"),
            matching_tasks[0] if matching_tasks else None,
        )
        if existing_task is not None:
            db.commit()
            db.refresh(existing_task)
            return existing_task

        task = AutomationTask(
            user_id=user.id,
            task_type="connect_platform",
            payload={"user_id": user.id, "platform": platform, "visible": True},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task


@router.post("/{platform}/disconnect", response_model=ConnectionRead)
def disconnect(platform: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=404, detail="Unsupported platform")
    with serialize_connection_write(user.id):
        # Acquire the same database lock used by every other connection writer
        # before changing session files, so disconnect cannot interleave its
        # persisted state with a worker update.
        row = get_or_create_connection(db, user.id, platform)
        clear_session_state(platform)
        row.status = "not_connected"
        row.account_label = None
        row.session_path = None
        row.capabilities = dict(DEFAULT_CAPABILITIES)
        row.last_verified_at = utc_now()
        row.last_error = None
        db.commit()
        db.refresh(row)
        return row


@router.post("/{platform}/cancel", response_model=ConnectionRead)
def cancel_connection(
    platform: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=404, detail="Unsupported platform")
    with serialize_connection_write(user.id):
        row = get_or_create_connection(db, user.id, platform)
        active_tasks = db.scalars(
            select(AutomationTask)
            .where(
                AutomationTask.user_id == user.id,
                AutomationTask.task_type == "connect_platform",
                AutomationTask.status.in_(("queued", "running")),
            )
            .order_by(AutomationTask.id.asc())
        ).all()
        matching_tasks = [
            task
            for task in active_tasks
            if isinstance(task.payload, dict)
            and str(task.payload.get("platform") or "").strip().lower() == platform
        ]
        has_running_task = any(task.status == "running" for task in matching_tasks)
        now = utc_now()
        for task in matching_tasks:
            task.status = "cancelled"
            task.error = "Cancelled by user"
            task.locked_at = None
            task.finished_at = now

        # Cookie-backed logins can be cleared immediately. A running persistent
        # profile is removed by the worker after Playwright closes its browser.
        if not (
            has_running_task and platform in PERSISTENT_PROFILE_PLATFORMS
        ):
            clear_session_state(platform)

        row.status = "not_connected"
        row.session_path = None
        row.capabilities = dict(DEFAULT_CAPABILITIES)
        row.last_verified_at = now
        row.last_error = None
        db.commit()
        db.refresh(row)
        return row
