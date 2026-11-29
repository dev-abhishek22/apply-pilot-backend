from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config import load_config
from tools.profile import PROFILE
from ..database import get_db
from ..deps import current_user
from ..models import CandidateProfile, Certification, Education, ProfileSkill, User
from ..resume_store import register_existing_config_resume
from ..schemas import LoginRequest, SignupRequest, UserRead
from ..security import create_session_token, hash_password, verify_password
from ..settings import settings


router = APIRouter(prefix="/v1/auth", tags=["auth"])
logger = logging.getLogger(__name__)


def _decimal(value) -> Decimal | None:
    if value in (None, ""):
        return None
    match = re.search(r"\d+(?:\.\d+)?", str(value).replace(",", ""))
    if not match:
        return None
    try:
        return Decimal(match.group(0))
    except InvalidOperation:
        return None


def _integer(value) -> int | None:
    number = _decimal(value)
    return int(number) if number is not None else None


def _boolean(value, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    normalized = str(value).strip().lower()
    if normalized in {"no", "false", "0", "not required", "not needed"}:
        return False
    if normalized in {"yes", "true", "1"}:
        return True
    return default


def _date(value):
    raw = str(value or "").strip()
    for pattern in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def _employment_status(value) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if "notice" in normalized or "resign" in normalized:
        return "notice_period"
    if "student" in normalized:
        return "student"
    if "unemploy" in normalized or "immediate" in normalized:
        return "unemployed"
    if "employ" in normalized or "working" in normalized:
        return "employed"
    return normalized[:64]


def _remote_preference(value) -> str:
    normalized = str(value or "any").strip().lower()
    if "remote" in normalized:
        return "remote"
    if "hybrid" in normalized:
        return "hybrid"
    if "office" in normalized or "onsite" in normalized or "on-site" in normalized:
        return "onsite"
    return "any"


def _cookie(response: Response, token: str, *, remember_me: bool) -> None:
    """Set either a browser-session cookie or a persistent seven-day cookie."""
    response.set_cookie(
        settings.cookie_name,
        token,
        max_age=settings.token_ttl_days * 86400 if remember_me else None,
        httponly=True,
        secure=False,
        samesite="lax",
        path="/",
    )


def seed_profile_from_config(db: Session, user: User, overwrite: bool = False) -> CandidateProfile:
    cfg = load_config()
    profile = db.scalar(select(CandidateProfile).where(CandidateProfile.user_id == user.id))
    if not profile:
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()
    if overwrite or not profile.location:
        profile.phone = cfg.phone or profile.phone
        profile.location = cfg.location or profile.location or "India"
        profile.country = "India"
        total_experience = _decimal(
            cfg.autofill.get("total_experience", cfg.experience_years)
        ) or Decimal(str(cfg.experience_years or 0))
        profile.total_experience_months = round(float(total_experience) * 12)
        profile.employment_status = _employment_status(
            cfg.autofill.get("current_status")
            or cfg.autofill.get("employment_status")
        ) or profile.employment_status
        profile.headline = cfg.autofill.get("current_title") or profile.headline or PROFILE.title
        profile.target_roles = list(cfg.autofill.get("target_roles") or PROFILE.target_roles)
        profile.preferred_locations = list(
            cfg.autofill.get("preferred_locations") or PROFILE.preferred_locations
        )
        profile.avoided_keywords = list(
            cfg.autofill.get("avoid_keywords") or PROFILE.avoid_keywords
        )
        profile.avoided_companies = list(cfg.autofill.get("avoid_companies", []))
        profile.notice_period_days = _integer(cfg.autofill.get("notice_period"))
        profile.current_ctc = _decimal(cfg.autofill.get("current_ctc"))
        profile.expected_ctc = _decimal(cfg.autofill.get("expected_ctc"))
        profile.work_authorization = (
            str(cfg.autofill.get("work_authorized_india") or "").strip() or None
        )
        profile.requires_sponsorship = _boolean(
            cfg.autofill.get("requires_sponsorship"), False
        )
        profile.willing_to_relocate = _boolean(
            cfg.autofill.get("willing_to_relocate"), True
        )
        profile.remote_preference = _remote_preference(
            cfg.autofill.get("work_preference")
        )
        profile.gender = (
            str(cfg.autofill.get("gender") or "").strip().lower() or None
        )
        profile.date_of_birth = _date(cfg.autofill.get("date_of_birth"))
        profile.min_match_score = _decimal(cfg.search.get("save_min_score")) or Decimal("0.5")
        employment_types = []
        if cfg.autofill.get("full_time_organizations"):
            employment_types.append("full_time")
        if cfg.autofill.get("internship_organizations"):
            employment_types.append("internship")
        profile.employment_types = employment_types or list(profile.employment_types or [])
        custom_answers = dict(profile.custom_answers or {})
        for key in (
            "accept_any_location",
            "contract_based",
            "current_company",
            "expected_ctc_note",
            "full_time_organizations",
            "internship_experience",
            "internship_organizations",
            "last_working_day",
            "notice_period_negotiable",
            "notice_period_negotiable_days",
            "primary_cloud",
            "total_organizations",
        ):
            if key in cfg.autofill:
                custom_answers[key] = cfg.autofill[key]
        profile.custom_answers = custom_answers
        experience = cfg.autofill.get("experience", {})
        if experience and (overwrite or not profile.skills):
            profile.skills.clear()
            for name, years in experience.items():
                try:
                    months = round(float(years) * 12)
                except (TypeError, ValueError):
                    months = 0
                profile.skills.append(ProfileSkill(name=str(name), experience_months=months))
        college = str(cfg.autofill.get("college") or "").strip()
        degree = str(cfg.autofill.get("highest_qualification") or "").strip()
        if college and degree and (overwrite or not profile.educations):
            profile.educations.clear()
            profile.educations.append(
                Education(
                    institution=college,
                    degree=degree,
                    start_year=_integer(cfg.autofill.get("education_start_year")),
                    end_year=_integer(cfg.autofill.get("graduation_year")),
                    grade=str(cfg.autofill.get("cgpa") or "").strip() or None,
                )
            )
        certifications = cfg.autofill.get("certifications") or []
        if isinstance(certifications, str):
            certifications = [certifications]
        if overwrite or (certifications and not profile.certifications):
            profile.certifications.clear()
            profile.certifications.extend(
                Certification(name=str(name).strip())
                for name in certifications
                if str(name).strip()
            )
    return profile


@router.post("/signup", response_model=UserRead, status_code=201)
def signup(payload: SignupRequest, response: Response, db: Session = Depends(get_db)):
    if int(db.scalar(select(func.count(User.id))) or 0) > 0:
        raise HTTPException(status_code=409, detail="Owner account already exists")
    user = User(email=str(payload.email).lower(), password_hash=hash_password(payload.password),
                display_name=payload.display_name.strip())
    db.add(user); db.flush(); seed_profile_from_config(db, user); db.commit(); db.refresh(user)
    try:
        register_existing_config_resume(db, user.id)
    except Exception:
        db.rollback()
        logger.exception("Owner created, but existing local profile files could not be imported")
    _cookie(response, create_session_token(user.id), remember_me=True)
    return user


@router.post("/login", response_model=UserRead)
def login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == str(payload.email).lower()))
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    _cookie(
        response,
        create_session_token(user.id),
        remember_me=payload.remember_me,
    )
    return user


@router.post("/logout", status_code=204)
def logout(response: Response):
    response.delete_cookie(settings.cookie_name, path="/")


@router.get("/me", response_model=UserRead)
def me(user: User = Depends(current_user)):
    return user
