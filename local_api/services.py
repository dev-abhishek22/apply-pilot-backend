from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from config import load_config, save_config
from .models import (
    CandidateProfile,
    PlatformConnection,
    Resume,
    User,
)


def load_full_profile(db: Session, user_id: int) -> CandidateProfile | None:
    return db.scalar(
        select(CandidateProfile)
        .where(CandidateProfile.user_id == user_id)
        .options(
            selectinload(CandidateProfile.skills),
            selectinload(CandidateProfile.work_experiences),
            selectinload(CandidateProfile.educations),
            selectinload(CandidateProfile.certifications),
        )
    )


def _plain_number(value: Decimal | None) -> float | str:
    if value is None:
        return ""
    return float(value)


def _authorization_answer(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return ""
    if any(token in normalized for token in ("not authorized", "no", "require visa")):
        return "No"
    if any(token in normalized for token in ("yes", "authorized", "citizen", "india")):
        return "Yes"
    return str(value).strip()


def _legacy_employment_status(value: str | None) -> str:
    return {
        "employed": "Employed, Currently working",
        "notice_period": "Serving notice period",
        "unemployed": "Unemployed, Available immediately",
        "student": "Student",
    }.get(str(value or "").lower(), str(value or ""))


def sync_profile_to_legacy_config(
    db: Session,
    user_id: int,
    *,
    replace_empty_work: bool = False,
    replace_empty_education: bool = False,
    replace_empty_certifications: bool = False,
) -> None:
    """Keep the Playwright autofill config aligned with the database profile.

    Only candidate/autofill fields are updated. Credentials, database settings,
    browser settings, search settings, and the active resume path are preserved.
    """
    user = db.get(User, user_id)
    profile = load_full_profile(db, user_id)
    if user is None or profile is None:
        return

    config = load_config()
    config.name = user.display_name
    config.email = user.email
    config.phone = profile.phone or ""
    config.location = profile.location or profile.country or "India"
    experience_years = round(max(profile.total_experience_months, 0) / 12, 2)
    config.experience_years = experience_years

    autofill = dict(config.autofill or {})
    autofill.update(
        {
            "current_status": _legacy_employment_status(profile.employment_status),
            "current_title": profile.headline or "",
            "current_location": config.location,
            "total_experience": experience_years,
            "notice_period": (
                f"{profile.notice_period_days} days"
                if profile.notice_period_days is not None
                else ""
            ),
            "current_ctc": _plain_number(profile.current_ctc),
            "expected_ctc": _plain_number(profile.expected_ctc),
            "preferred_locations": list(profile.preferred_locations or []),
            "target_roles": list(profile.target_roles or []),
            "avoid_keywords": list(profile.avoided_keywords or []),
            "work_preference": profile.remote_preference or "any",
            "gender": profile.gender or "",
            "date_of_birth": (
                profile.date_of_birth.isoformat() if profile.date_of_birth else ""
            ),
            "requires_sponsorship": (
                "Yes" if profile.requires_sponsorship else "No"
            ),
            "willing_to_relocate": (
                "Yes" if profile.willing_to_relocate else "No"
            ),
            "work_authorized_india": _authorization_answer(profile.work_authorization),
            "avoid_companies": list(profile.avoided_companies or []),
            "experience": {
                skill.name: round(max(skill.experience_months, 0) / 12, 2)
                for skill in profile.skills
            },
        }
    )

    current_work = next(
        (item for item in profile.work_experiences if item.is_current),
        profile.work_experiences[0] if profile.work_experiences else None,
    )
    if current_work:
        autofill["current_company"] = current_work.company
        autofill["current_title"] = current_work.title
    elif replace_empty_work:
        autofill["current_company"] = ""
    if profile.work_experiences or replace_empty_work:
        autofill["full_time_organizations"] = [
            item.company
            for item in profile.work_experiences
            if (item.employment_type or "").lower() != "internship"
        ]
        autofill["internship_organizations"] = [
            item.company
            for item in profile.work_experiences
            if (item.employment_type or "").lower() == "internship"
        ]
        autofill["total_organizations"] = len(profile.work_experiences)

    education = max(
        profile.educations,
        key=lambda item: item.end_year or item.start_year or 0,
        default=None,
    )
    if education:
        autofill.update(
            {
                "highest_qualification": education.degree,
                "college": education.institution,
                "education_start_year": education.start_year or "",
                "graduation_year": education.end_year or "",
                "cgpa": education.grade or "",
            }
        )
    elif replace_empty_education:
        autofill.update(
            {
                "highest_qualification": "",
                "college": "",
                "education_start_year": "",
                "graduation_year": "",
                "cgpa": "",
            }
        )
    if profile.certifications or replace_empty_certifications:
        autofill["certifications"] = [item.name for item in profile.certifications]
    config.autofill = autofill
    save_config(config)


def candidate_snapshot(db: Session, user_id: int, *, max_days_old: int = 30) -> dict[str, Any]:
    profile = load_full_profile(db, user_id)
    if profile is None:
        raise ValueError("Candidate profile is missing")
    connected = db.scalars(
        select(PlatformConnection.platform).where(
            PlatformConnection.user_id == user_id,
            PlatformConnection.status == "connected",
        )
    ).all()
    has_resume = bool(
        db.scalar(
            select(Resume.id).where(
                Resume.user_id == user_id,
                Resume.is_active.is_(True),
            )
        )
    )
    answers = profile.custom_answers or {}
    return {
        "experience_years": round(profile.total_experience_months / 12, 2),
        "location": profile.location or profile.country or "India",
        "skills": [item.name for item in profile.skills],
        "target_roles": list(profile.target_roles or []),
        "preferred_locations": list(profile.preferred_locations or []),
        "avoid_keywords": list(profile.avoided_keywords or []),
        "avoid_companies": list(profile.avoided_companies or []),
        "hard_avoid_companies": list(answers.get("hard_avoid_companies") or []),
        "min_match_score": float(profile.min_match_score),
        "experience_tolerance_years": profile.experience_tolerance_months / 12,
        "max_days_old": max_days_old,
        "allow_senior_titles": bool(answers.get("allow_senior_titles", False)),
        "has_active_resume": has_resume,
        "connected_platforms": list(connected),
    }
