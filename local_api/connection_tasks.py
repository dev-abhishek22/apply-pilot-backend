"""Shared platform-connection task handler for embedded and standalone workers."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from automation.queue import TaskEnvelope
from config import load_config
from tools.session import interactive_login
from .database import SessionLocal
from .models import PlatformConnection, utc_now
from .routers.connections import has_state, session_path


def _set_connection(
    user_id: int,
    platform: str,
    *,
    status: str,
    error: str | None = None,
) -> None:
    with SessionLocal.begin() as db:
        row = db.scalar(
            select(PlatformConnection).where(
                PlatformConnection.user_id == user_id,
                PlatformConnection.platform == platform,
            )
        )
        if row is None:
            row = PlatformConnection(user_id=user_id, platform=platform)
            db.add(row)
        row.status = status
        row.last_error = error
        row.last_verified_at = utc_now()
        row.session_path = str(session_path(platform)) if has_state(platform) else None
        account = (load_config().credentials.get(platform) or {}).get("email")
        row.account_label = account or row.account_label


async def connect_platform_handler(task: TaskEnvelope) -> dict[str, Any]:
    user_id = int(task.payload.get("user_id") or 0)
    platform = str(task.payload.get("platform") or "").strip().lower()
    if user_id <= 0 or not platform:
        raise ValueError("connect_platform task requires user_id and platform")
    _set_connection(user_id, platform, status="connecting")
    try:
        result = await interactive_login(platform)
    except Exception as exc:
        _set_connection(user_id, platform, status="error", error=str(exc)[:10_000])
        raise
    connected = bool(result.get("success")) and has_state(platform)
    if result.get("looks_logged_in") is False:
        connected = False
    _set_connection(
        user_id,
        platform,
        status="connected" if connected else "needs_attention",
        error=None
        if connected
        else str(result.get("error") or result.get("note") or "Login was not confirmed"),
    )
    return dict(result)
