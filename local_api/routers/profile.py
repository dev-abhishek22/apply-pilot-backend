from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from ..database import get_db
from ..deps import current_user
from ..models import CandidateProfile, Certification, Education, ProfileSkill, User, WorkExperience
from ..resume_store import register_existing_config_resume
from ..schemas import CertificationInput, CertificationRead, EducationInput, EducationRead, ProfileRead, ProfileUpdate, SkillInput, SkillRead, WorkExperienceInput, WorkExperienceRead
from ..services import sync_profile_to_legacy_config
from .auth import seed_profile_from_config


router = APIRouter(prefix="/v1/profile", tags=["profile"])


def get_profile(db: Session, user_id: int) -> CandidateProfile:
    profile = db.scalar(select(CandidateProfile).where(CandidateProfile.user_id == user_id).options(
        selectinload(CandidateProfile.skills), selectinload(CandidateProfile.work_experiences),
        selectinload(CandidateProfile.educations), selectinload(CandidateProfile.certifications)))
    if not profile:
        profile = CandidateProfile(user_id=user_id); db.add(profile); db.commit()
        return get_profile(db, user_id)
    return profile


@router.get("", response_model=ProfileRead)
def read_profile(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return get_profile(db, user.id)


@router.patch("", response_model=ProfileRead)
def patch_profile(payload: ProfileUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    profile = get_profile(db, user.id)
    for key, value in payload.model_dump(exclude_unset=True).items(): setattr(profile, key, value)
    db.commit(); sync_profile_to_legacy_config(db, user.id); return get_profile(db, user.id)


@router.post("/import-existing-config", response_model=ProfileRead)
def import_existing(user: User = Depends(current_user), db: Session = Depends(get_db)):
    seed_profile_from_config(db, user, overwrite=True); db.commit()
    register_existing_config_resume(db, user.id)
    return get_profile(db, user.id)


def _replace(db: Session, model, profile_id: int, values: list[dict]):
    db.execute(delete(model).where(model.profile_id == profile_id))
    rows = [model(profile_id=profile_id, **value) for value in values]
    db.add_all(rows); db.commit(); return rows


@router.put("/skills", response_model=list[SkillRead])
def replace_skills(payload: list[SkillInput], user: User = Depends(current_user), db: Session = Depends(get_db)):
    names = [item.name.casefold() for item in payload]
    if len(names) != len(set(names)): raise HTTPException(status_code=400, detail="Duplicate skills")
    rows = _replace(db, ProfileSkill, get_profile(db, user.id).id, [item.model_dump() for item in payload])
    sync_profile_to_legacy_config(db, user.id); return rows


@router.put("/work-experiences", response_model=list[WorkExperienceRead])
def replace_work(payload: list[WorkExperienceInput], user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _replace(db, WorkExperience, get_profile(db, user.id).id, [item.model_dump() for item in payload])
    sync_profile_to_legacy_config(db, user.id, replace_empty_work=True); return rows


@router.put("/educations", response_model=list[EducationRead])
def replace_education(payload: list[EducationInput], user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _replace(db, Education, get_profile(db, user.id).id, [item.model_dump() for item in payload])
    sync_profile_to_legacy_config(db, user.id, replace_empty_education=True); return rows


@router.put("/certifications", response_model=list[CertificationRead])
def replace_certifications(payload: list[CertificationInput], user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _replace(db, Certification, get_profile(db, user.id).id, [item.model_dump() for item in payload])
    sync_profile_to_legacy_config(db, user.id, replace_empty_certifications=True); return rows
