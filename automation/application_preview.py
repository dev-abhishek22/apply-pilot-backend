"""Secure, local-only storage for live application browser previews."""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from config import APP_DIR


PREVIEW_DIR = APP_DIR / "application-previews"
DEFAULT_RETENTION_SECONDS = 60 * 60
MAX_PREVIEW_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class ApplicationPreview:
    content: bytes
    updated_at_ns: int


def _batch_id(value: int | str) -> int:
    batch_id = int(value)
    if batch_id <= 0:
        raise ValueError("Application preview requires a positive batch id")
    return batch_id


def preview_path(batch_id: int | str) -> Path:
    """Return a non-secret path derived only from a validated integer id."""
    return PREVIEW_DIR / f"batch-{_batch_id(batch_id)}.jpg"


def _retention_seconds() -> int:
    raw = os.getenv(
        "JOB_APPLY_PREVIEW_RETENTION_SECONDS",
        str(DEFAULT_RETENTION_SECONDS),
    )
    try:
        return min(24 * 60 * 60, max(60, int(raw)))
    except ValueError:
        return DEFAULT_RETENTION_SECONDS


def prune_application_previews(*, now: float | None = None) -> None:
    """Remove stale frames so screenshots do not accumulate indefinitely."""
    if not PREVIEW_DIR.is_dir():
        return
    cutoff = (time.time() if now is None else float(now)) - _retention_seconds()
    for path in PREVIEW_DIR.glob("batch-*.jpg"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            # Preview cleanup must never interrupt an application attempt.
            continue


def store_application_preview(batch_id: int | str, content: bytes) -> Path:
    """Atomically store one JPEG frame with owner-only filesystem access."""
    data = bytes(content)
    if not data:
        raise ValueError("Application preview frame is empty")
    if len(data) > MAX_PREVIEW_BYTES:
        raise ValueError("Application preview frame exceeds 2 MiB")
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.chmod(0o700)
    destination = preview_path(batch_id)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.stem}-",
        suffix=".tmp",
        dir=PREVIEW_DIR,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.chmod(0o600)
        temporary_path.replace(destination)
        destination.chmod(0o600)
    finally:
        temporary_path.unlink(missing_ok=True)
    prune_application_previews()
    return destination


def read_application_preview(batch_id: int | str) -> ApplicationPreview | None:
    """Read the current frame, returning ``None`` when it is not available."""
    path = preview_path(batch_id)
    try:
        stat = path.stat()
        if stat.st_mtime < time.time() - _retention_seconds():
            path.unlink(missing_ok=True)
            return None
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not content:
        return None
    return ApplicationPreview(content=content, updated_at_ns=stat.st_mtime_ns)


def delete_application_preview(batch_id: int | str) -> None:
    """Remove a previous frame before a durable batch starts or restarts."""
    try:
        preview_path(batch_id).unlink(missing_ok=True)
    except OSError:
        pass
