from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError
from pypdf import PdfReader
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from config import load_config, save_config
from ..database import get_db
from ..deps import current_user
from ..models import (
    CandidateProfile,
    Certification,
    Education,
    ProfileSkill,
    Resume,
    User,
    WorkExperience,
)
from ..resume_parser import parse_resume_text
from ..schemas import (
    PaginatedResponse,
    ProfileRead,
    ResumeProfileImportPreview,
    ResumeProfileImportRequest,
    ResumeRead,
    WorkExperienceInput,
)
from ..services import sync_profile_to_legacy_config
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


def _profile(db: Session, user_id: int) -> CandidateProfile:
    profile = db.scalar(
        select(CandidateProfile)
        .where(CandidateProfile.user_id == user_id)
        .options(
            selectinload(CandidateProfile.skills),
            selectinload(CandidateProfile.work_experiences),
            selectinload(CandidateProfile.educations),
            selectinload(CandidateProfile.certifications),
        )
        .execution_options(populate_existing=True)
    )
    if profile is None:
        profile = CandidateProfile(user_id=user_id)
        db.add(profile)
        db.flush()
    return profile


def _profile_preview(row: Resume) -> dict:
    if row.parse_status == "failed":
        raise HTTPException(
            status_code=422,
            detail=(
                "Resume text extraction failed. Scanned/image-only PDFs need OCR, "
                "which is not supported yet. Upload a text-based PDF."
            ),
        )
    if not str(row.extracted_text or "").strip():
        raise HTTPException(
            status_code=422,
            detail=(
                "No readable text was found in this resume. Scanned/image-only PDFs "
                "need OCR, which is not supported yet. Upload a text-based PDF."
            ),
        )
    try:
        parsed = parse_resume_text(row.extracted_text or "")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "resume_id": row.id,
        "original_filename": row.original_filename,
        "parse_status": row.parse_status,
        **parsed,
    }


def _empty_scalar(value) -> bool:
    return value is None or value == "" or value == 0


def _selected_indexes(values: list, indexes: list[int], label: str) -> list[tuple[int, object]]:
    invalid = [index for index in indexes if index >= len(values)]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {label} selection index: {invalid[0]}",
        )
    return [(index, values[index]) for index in indexes]


def _normalized_words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(value or "").casefold().replace("&", " and "))


def _degree_family(value: str) -> str | None:
    normalized = " ".join(_normalized_words(value))
    families = (
        ("phd", r"\b(?:ph\s*d|doctor(?:ate)?(?:\s+of\s+philosophy)?)\b"),
        ("mtech", r"\b(?:m\s*tech|master(?:s)?\s+of\s+technology)\b"),
        ("btech", r"\b(?:b\s*tech|bachelor(?:s)?\s+of\s+technology)\b"),
        ("meng", r"\b(?:m\s*e|master(?:s)?\s+of\s+engineering)\b"),
        ("beng", r"\b(?:b\s*e|bachelor(?:s)?\s+of\s+engineering)\b"),
        ("msc", r"\b(?:m\s*sc|master(?:s)?\s+of\s+science)\b"),
        ("bsc", r"\b(?:b\s*sc|bachelor(?:s)?\s+of\s+science)\b"),
        ("mca", r"\bm\s*c\s*a\b"),
        ("bca", r"\bb\s*c\s*a\b"),
        ("mba", r"\bm\s*b\s*a\b"),
        ("bba", r"\bb\s*b\s*a\b"),
        ("diploma", r"\bdiploma\b"),
    )
    return next((name for name, pattern in families if re.search(pattern, normalized)), None)


def _institution_brand(value: str) -> str | None:
    # A location suffix after a comma is metadata, not part of the institution.
    words = _normalized_words(str(value or "").split(",", 1)[0])
    institution_terms = {"college", "university", "institute", "school", "academy", "polytechnic"}
    generic_prefixes = {
        "all", "central", "government", "govt", "indian", "international",
        "national", "state", "technical", "technology",
    }
    for index, word in enumerate(words):
        if word not in institution_terms:
            continue
        distinctive = [item for item in words[:index] if item not in generic_prefixes]
        if distinctive:
            return " ".join(words[: index + 1])
        return None
    return None


def _same_education(existing: Education, candidate: dict) -> bool:
    existing_words = " ".join(_normalized_words(existing.institution))
    candidate_words = " ".join(_normalized_words(candidate.get("institution") or ""))
    institutions_match = bool(existing_words and existing_words == candidate_words)
    if not institutions_match:
        existing_brand = _institution_brand(existing.institution)
        candidate_brand = _institution_brand(candidate.get("institution") or "")
        institutions_match = bool(existing_brand and existing_brand == candidate_brand)

    existing_family = _degree_family(existing.degree)
    candidate_family = _degree_family(candidate.get("degree") or "")
    degrees_match = bool(existing_family and existing_family == candidate_family)
    if not degrees_match:
        degrees_match = (
            " ".join(_normalized_words(existing.degree))
            == " ".join(_normalized_words(candidate.get("degree") or ""))
        )
    return institutions_match and degrees_match


@router.get("", response_model=PaginatedResponse[ResumeRead])
def list_resumes(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=500, deprecated=True),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    size = limit if limit is not None else page_size
    where = Resume.user_id == user.id
    total = int(db.scalar(select(func.count(Resume.id)).where(where)) or 0)
    rows = db.scalars(
        select(Resume)
        .where(where)
        .order_by(
            Resume.is_active.desc(),
            Resume.created_at.desc(),
            Resume.id.desc(),
        )
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    return {
        "items": rows,
        "total": total,
        "page": page,
        "page_size": size,
        "pages": (total + size - 1) // size,
    }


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


@router.post(
    "/{resume_id}/profile-import/preview",
    response_model=ResumeProfileImportPreview,
)
def preview_profile_import(
    resume_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return _profile_preview(_resume(db, user.id, resume_id))


@router.post(
    "/{resume_id}/profile-import/apply",
    response_model=ProfileRead,
)
def apply_profile_import(
    resume_id: int,
    payload: ResumeProfileImportRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Merge explicitly selected resume values into the candidate profile.

    Scalar values only fill empty profile fields. Collections are merged and
    deduplicated, never replaced, so importing a resume cannot erase or silently
    overwrite a value the user already reviewed.
    """

    preview = _profile_preview(_resume(db, user.id, resume_id))
    parsed_basics = dict(preview["basics"])
    if payload.basic_overrides:
        parsed_basics.update(payload.basic_overrides.model_dump(exclude_unset=True))

    parsed_skills = {item["name"].casefold(): item for item in preview["skills"]}
    selected_skill_keys = {item.casefold() for item in payload.skill_names}
    missing_skills = sorted(selected_skill_keys - set(parsed_skills))
    if missing_skills:
        raise HTTPException(
            status_code=400,
            detail=f"Skill was not found in this resume preview: {missing_skills[0]}",
        )
    for original_name, override in payload.skill_overrides.items():
        key = original_name.casefold()
        if key not in parsed_skills:
            raise HTTPException(
                status_code=400,
                detail=f"Skill override does not match the preview: {original_name}",
            )
        parsed_skills[key] = override.model_dump()

    selected_work = _selected_indexes(
        preview["work_experiences"], payload.work_experience_indexes, "work experience"
    )
    selected_education = _selected_indexes(
        preview["educations"], payload.education_indexes, "education"
    )
    selected_certifications = _selected_indexes(
        preview["certifications"], payload.certification_indexes, "certification"
    )
    if not (
        payload.basic_fields
        or payload.skill_names
        or selected_work
        or selected_education
        or selected_certifications
    ):
        raise HTTPException(status_code=400, detail="Select at least one value to import")

    for index, override in payload.work_experience_overrides.items():
        selected_work = [
            (item_index, override.model_dump() if item_index == index else value)
            for item_index, value in selected_work
        ]
    for index, override in payload.education_overrides.items():
        selected_education = [
            (item_index, override.model_dump() if item_index == index else value)
            for item_index, value in selected_education
        ]
    for index, override in payload.certification_overrides.items():
        selected_certifications = [
            (item_index, override.model_dump() if item_index == index else value)
            for item_index, value in selected_certifications
        ]

    validated_work: list[tuple[int, dict]] = []
    for index, value in selected_work:
        try:
            complete = WorkExperienceInput.model_validate(value)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Work experience {index + 1} is incomplete. Add both company "
                    "and title before importing it."
                ),
            ) from exc
        validated_work.append((index, complete.model_dump()))
    selected_work = validated_work

    try:
        profile = _profile(db, user.id)
        for field in payload.basic_fields:
            value = parsed_basics.get(field)
            if value not in (None, "") and _empty_scalar(getattr(profile, field)):
                setattr(profile, field, value)

        existing_skills = {item.name.casefold(): item for item in profile.skills}
        rank = {"beginner": 0, "intermediate": 1, "advanced": 2, "expert": 3}
        for key in selected_skill_keys:
            value = parsed_skills[key]
            imported_key = str(value["name"]).casefold()
            existing = existing_skills.get(imported_key)
            if existing is None:
                row = ProfileSkill(profile_id=profile.id, **value)
                db.add(row)
                existing_skills[imported_key] = row
                continue
            imported_months = int(value.get("experience_months") or 0)
            if existing.experience_months == 0 and imported_months:
                existing.experience_months = imported_months
            if not existing.last_used_year and value.get("last_used_year"):
                existing.last_used_year = value["last_used_year"]
            imported_level = str(value.get("proficiency") or "intermediate")
            if rank.get(imported_level, 1) > rank.get(existing.proficiency, 1):
                existing.proficiency = imported_level
            existing.is_primary = existing.is_primary or bool(value.get("is_primary"))

        work_keys = {
            (item.company.casefold(), item.title.casefold(), item.start_date)
            for item in profile.work_experiences
        }
        for _, value in selected_work:
            key = (
                value["company"].casefold(),
                value["title"].casefold(),
                value["start_date"],
            )
            if key not in work_keys:
                db.add(WorkExperience(profile_id=profile.id, **value))
                work_keys.add(key)

        education_rows = list(profile.educations)
        for _, value in selected_education:
            if any(_same_education(item, value) for item in education_rows):
                continue
            row = Education(profile_id=profile.id, **value)
            db.add(row)
            education_rows.append(row)

        certification_keys = {
            (item.name.casefold(), (item.issuer or "").casefold())
            for item in profile.certifications
        }
        for _, value in selected_certifications:
            key = (value["name"].casefold(), (value.get("issuer") or "").casefold())
            if key not in certification_keys:
                db.add(Certification(profile_id=profile.id, **value))
                certification_keys.add(key)

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    sync_profile_to_legacy_config(db, user.id)
    return _profile(db, user.id)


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
