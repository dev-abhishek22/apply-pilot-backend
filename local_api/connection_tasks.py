"""Shared platform-connection task handler for embedded and standalone workers."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select

from automation.queue import TaskEnvelope
from tools.session import (
    LoginCancelledError,
    PERSISTENT_PROFILE_PLATFORMS,
    interactive_login,
)
from .database import SessionLocal
from .models import AutomationTask, utc_now
from .routers.connections import (
    clear_session_state,
    configured_account_label,
    get_or_create_connection,
    has_state,
    serialize_connection_write,
    session_path,
)


def _connection_task_cancelled_sync(task_id: int | str) -> bool:
    with SessionLocal() as db:
        status = db.scalar(
            select(AutomationTask.status).where(
                AutomationTask.id == int(task_id)
            )
        )
    return status == "cancelled"


async def _connection_task_cancelled(task_id: int | str) -> bool:
    return await asyncio.to_thread(_connection_task_cancelled_sync, task_id)


def _cancelled_result(platform: str) -> dict[str, Any]:
    return {
        "success": False,
        "cancelled": True,
        "platform": platform,
        "note": "Login cancelled by user",
    }


def _set_connection(
    user_id: int,
    platform: str,
    *,
    status: str,
    error: str | None = None,
    task_id: int | str | None = None,
    verified_account_label: str | None = None,
) -> bool:
    with serialize_connection_write(user_id):
        with SessionLocal.begin() as db:
            row = get_or_create_connection(db, user_id, platform)
            if task_id is not None:
                task = db.get(AutomationTask, int(task_id))
                if task is None or task.status == "cancelled":
                    return False
            row.status = status
            row.last_error = error
            row.last_verified_at = utc_now()
            row.session_path = (
                str(session_path(platform))
                if status == "connected" and has_state(platform)
                else None
            )
            verified_label = str(verified_account_label or "").strip()[:255]
            if verified_label:
                # The authenticated browser session is authoritative and must
                # replace a stale label left by an earlier account login.
                row.account_label = verified_label
            else:
                account = configured_account_label(platform)
                row.account_label = row.account_label or account
    return True


async def connect_platform_handler(task: TaskEnvelope) -> dict[str, Any]:
    user_id = int(task.payload.get("user_id") or 0)
    platform = str(task.payload.get("platform") or "").strip().lower()
    if user_id <= 0 or not platform:
        raise ValueError("connect_platform task requires user_id and platform")

    # A prior task may have completed while an older duplicate was still in
    # the durable queue. Reuse that session instead of opening another login
    # window. New API requests are idempotent, so this primarily drains tasks
    # created by older versions safely.
    # Cookie session files are only written after a completed login. A
    # persistent browser profile, by contrast, contains files as soon as the
    # browser opens, so its presence alone is not safe proof of authentication.
    if platform not in PERSISTENT_PROFILE_PLATFORMS and has_state(platform):
        if not _set_connection(
            user_id,
            platform,
            status="connected",
            task_id=task.id,
        ):
            clear_session_state(platform)
            return _cancelled_result(platform)
        return {
            "success": True,
            "platform": platform,
            "already_connected": True,
            "session_path": str(session_path(platform)),
        }

    if not _set_connection(
        user_id,
        platform,
        status="connecting",
        task_id=task.id,
    ):
        clear_session_state(platform)
        return _cancelled_result(platform)
    try:
        result = await interactive_login(
            platform,
            cancel_requested=lambda: _connection_task_cancelled(task.id),
        )
    except LoginCancelledError:
        clear_session_state(platform)
        return _cancelled_result(platform)
    except Exception as exc:
        if not _set_connection(
            user_id,
            platform,
            status="error",
            error=str(exc)[:10_000],
            task_id=task.id,
        ):
            clear_session_state(platform)
            return _cancelled_result(platform)
        raise

    # Cover a cancel request racing with the final cookie/profile save.
    if await _connection_task_cancelled(task.id):
        clear_session_state(platform)
        return _cancelled_result(platform)

    connected = bool(result.get("success")) and has_state(platform)
    if result.get("looks_logged_in") is False:
        connected = False
    updated = _set_connection(
        user_id,
        platform,
        status="connected" if connected else "needs_attention",
        error=None
        if connected
        else str(result.get("error") or result.get("note") or "Login was not confirmed"),
        task_id=task.id,
        verified_account_label=(
            str(result.get("account_label") or "").strip() or None
            if result.get("account_label_verified") is True
            else None
        ),
    )
    if not updated:
        clear_session_state(platform)
        return _cancelled_result(platform)
    return dict(result)
