from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

from pypdf import PdfReader
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from config import load_config, save_config
from .models import Resume
from .settings import ensure_runtime_dirs, settings


def register_existing_config_resume(db: Session, user_id: int) -> Resume | None:
    """Copy a configured PDF into private, versioned resume storage once."""
    config = load_config()
    source = Path(config.resume_path).expanduser() if config.resume_path else None
    if source is None or not source.is_file() or source.suffix.lower() != ".pdf":
        return None
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    existing = db.scalar(
        select(Resume).where(
            Resume.user_id == user_id,
            Resume.checksum_sha256 == checksum,
        )
    )
    if existing:
        db.execute(update(Resume).where(Resume.user_id == user_id).values(is_active=False))
        existing.is_active = True
        db.commit()
        config.resume_path = existing.storage_path
        save_config(config)
        return existing

    ensure_runtime_dirs()
    directory = settings.storage_dir / "resumes" / str(user_id)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    target = directory / f"{uuid.uuid4().hex}.pdf"
    temporary = target.with_suffix(".part")
    shutil.copyfile(source, temporary)
    temporary.chmod(0o600)
    os.replace(temporary, target)
    extracted, parse_status = "", "parsed"
    try:
        extracted = "\n".join(
            page.extract_text() or "" for page in PdfReader(str(target)).pages
        )
    except Exception:
        parse_status = "failed"
    version = int(
        db.scalar(select(func.count(Resume.id)).where(Resume.user_id == user_id)) or 0
    ) + 1
    db.execute(update(Resume).where(Resume.user_id == user_id).values(is_active=False))
    row = Resume(
        user_id=user_id,
        original_filename=source.name,
        storage_path=str(target),
        mime_type="application/pdf",
        size_bytes=target.stat().st_size,
        checksum_sha256=checksum,
        extracted_text=extracted or None,
        parse_status=parse_status,
        is_active=True,
        version=version,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    config.resume_path = row.storage_path
    save_config(config)
    return row
