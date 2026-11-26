from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pypdf import PdfReader
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from config import load_config, save_config
from ..database import get_db
from ..deps import current_user
from ..models import Resume, User
from ..schemas import ResumeRead
from ..settings import settings


router = APIRouter(prefix="/v1/resumes", tags=["resumes"])


def _extract_pdf_text(path: Path) -> str:
    reader = PdfReader(str(path))
    parts: list[str] = []
    remaining = max(0, settings.resume_max_text_chars)
    for index in range(min(len(reader.pages), max(1, settings.resume_max_pages))):
        if remaining <= 0:
            break
        text = reader.pages[index].extract_text() or ""
        parts.append(text[:remaining])
        remaining -= len(parts[-1])
    return "\n".join(parts)


def _resume(db: Session, user_id: int, resume_id: int) -> Resume:
    row = db.scalar(select(Resume).where(Resume.id == resume_id, Resume.user_id == user_id))
    if not row: raise HTTPException(status_code=404, detail="Resume not found")
    return row


def _legacy_path(path: str | None) -> None:
    config = load_config(); config.resume_path = path or ""; save_config(config)


@router.get("", response_model=list[ResumeRead])
def list_resumes(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Resume).where(Resume.user_id == user.id).order_by(Resume.created_at.desc())).all()


@router.post("", response_model=ResumeRead, status_code=201)
async def upload(file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    original = Path(file.filename or "resume.pdf").name
    if not original.lower().endswith(".pdf"): raise HTTPException(status_code=400, detail="Only PDF resumes are supported")
    content = await file.read(settings.max_resume_bytes + 1)
    if len(content) > settings.max_resume_bytes: raise HTTPException(status_code=413, detail="Resume is too large")
    if not content.startswith(b"%PDF"): raise HTTPException(status_code=400, detail="Invalid PDF")
    checksum = hashlib.sha256(content).hexdigest()
    existing = db.scalar(select(Resume).where(
        Resume.user_id == user.id,
        Resume.checksum_sha256 == checksum,
    ))
    if existing:
        raise HTTPException(
            status_code=409,
            detail={"message": "This resume is already uploaded", "resume_id": existing.id},
        )
    directory = settings.storage_dir / "resumes" / str(user.id)
    directory.mkdir(parents=True, exist_ok=True); directory.chmod(0o700)
    target = directory / f"{uuid.uuid4().hex}.pdf"; temporary = target.with_suffix(".part")
    temporary.write_bytes(content); temporary.chmod(0o600); os.replace(temporary, target)
    parse_status, extracted = "parsed", ""
    try:
        extracted = await asyncio.wait_for(
            asyncio.to_thread(_extract_pdf_text, target),
            timeout=max(0.1, settings.resume_parse_timeout_seconds),
        )
    except Exception:
        parse_status = "failed"
    version = int(db.scalar(select(func.count(Resume.id)).where(Resume.user_id == user.id)) or 0) + 1
    active = not bool(db.scalar(select(func.count(Resume.id)).where(Resume.user_id == user.id, Resume.is_active.is_(True))))
    row = Resume(user_id=user.id, original_filename=original, storage_path=str(target), mime_type="application/pdf",
                 size_bytes=len(content), checksum_sha256=checksum, extracted_text=extracted or None,
                 parse_status=parse_status, is_active=active, version=version)
    db.add(row); db.commit(); db.refresh(row)
    if active: _legacy_path(row.storage_path)
    return row


@router.get("/{resume_id}/download")
def download(resume_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = _resume(db, user.id, resume_id); path = Path(row.storage_path)
    if not path.is_file(): raise HTTPException(status_code=410, detail="Resume file is missing")
    return FileResponse(path, media_type=row.mime_type, filename=row.original_filename)


@router.post("/{resume_id}/activate", response_model=ResumeRead)
def activate(resume_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = _resume(db, user.id, resume_id)
    db.execute(update(Resume).where(Resume.user_id == user.id).values(is_active=False)); row.is_active = True
    db.commit(); db.refresh(row); _legacy_path(row.storage_path); return row


@router.delete("/{resume_id}", status_code=204)
def remove(resume_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = _resume(db, user.id, resume_id); was_active = row.is_active; path = Path(row.storage_path)
    db.delete(row); db.commit(); path.unlink(missing_ok=True)
    if was_active:
        replacement = db.scalar(select(Resume).where(Resume.user_id == user.id).order_by(Resume.created_at.desc()).limit(1))
        if replacement: replacement.is_active = True; db.commit(); _legacy_path(replacement.storage_path)
        else: _legacy_path(None)
