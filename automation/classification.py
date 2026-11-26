"""Explainable job classification and user-override policy.

Discovery is intentionally lossless: relevance concerns become warnings and a
recommendation state instead of deleting the listing.  Only integrity/safety
conditions (missing URL, expired listing, duplicate confirmed application)
block queueing.  A user can explicitly override relevance warnings without
bypassing those hard blockers.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from tools.profile import PROFILE, compute_match_score


class RecommendationState(StrEnum):
    RECOMMENDED = "recommended"
    NEEDS_REVIEW = "needs_review"
    MANUAL_REQUIRED = "manual_required"
    EXCLUDED = "excluded"


class UserDecision(StrEnum):
    NONE = "none"
    APPLY_ANYWAY = "apply_anyway"
    SAVED = "saved"
    DISMISSED = "dismissed"


@dataclass(frozen=True)
class CandidateSnapshot:
    """The profile fields required to score and classify one search run."""

    experience_years: float = 0.0
    location: str = "India"
    skills: tuple[str, ...] = ()
    target_roles: tuple[str, ...] = ()
    preferred_locations: tuple[str, ...] = ("India", "Remote")
    avoid_keywords: tuple[str, ...] = ()
    avoid_companies: tuple[str, ...] = ()
    hard_avoid_companies: tuple[str, ...] = ()
    min_match_score: float = 0.50
    experience_tolerance_years: float = 1.0
    max_days_old: int = 30
    allow_senior_titles: bool = False
    has_active_resume: bool = False
    connected_platforms: frozenset[str] = frozenset()

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CandidateSnapshot":
        def strings(key: str, default: Iterable[str] = ()) -> tuple[str, ...]:
            raw = value.get(key, default) or default
            if isinstance(raw, str):
                raw = [raw]
            return tuple(str(item).strip() for item in raw if str(item).strip())

        connected = value.get("connected_platforms", ()) or ()
        if isinstance(connected, str):
            connected = [connected]
        return cls(
            experience_years=float(value.get("experience_years") or 0),
            location=str(value.get("location") or "India"),
            skills=strings("skills"),
            target_roles=strings("target_roles"),
            preferred_locations=strings("preferred_locations", ("India", "Remote")),
            avoid_keywords=strings("avoid_keywords"),
            avoid_companies=strings("avoid_companies"),
            hard_avoid_companies=strings("hard_avoid_companies"),
            min_match_score=float(value.get("min_match_score") or 0.50),
            experience_tolerance_years=float(
                value.get("experience_tolerance_years") or 1.0
            ),
            max_days_old=int(value.get("max_days_old") or 30),
            allow_senior_titles=bool(value.get("allow_senior_titles", False)),
            has_active_resume=bool(value.get("has_active_resume", False)),
            connected_platforms=frozenset(str(item).lower() for item in connected),
        )


@dataclass(frozen=True)
class ClassificationResult:
    recommendation_state: RecommendationState
    automation_ready: bool
    match_score: float
    warnings: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    matched_skills: tuple[str, ...] = ()
    missing_skills: tuple[str, ...] = ()
    user_decision: UserDecision = UserDecision.NONE
    user_override: bool = False

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["recommendation_state"] = self.recommendation_state.value
        result["user_decision"] = self.user_decision.value
        result["warnings"] = list(self.warnings)
        result["blockers"] = list(self.blockers)
        result["matched_skills"] = list(self.matched_skills)
        result["missing_skills"] = list(self.missing_skills)
        return result


SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|lead|principal|staff|manager|architect|head)\b",
    re.IGNORECASE,
)


def _contains_any(text: str, values: Iterable[str]) -> bool:
    lowered = text.lower()
    return any(value.strip().lower() in lowered for value in values if value.strip())


def _company_matches(company: str, values: Iterable[str]) -> bool:
    company_norm = company.strip().lower()
    return bool(company_norm) and any(
        candidate.strip().lower() in company_norm
        or company_norm in candidate.strip().lower()
        for candidate in values
        if candidate.strip()
    )


def _has_valid_url(job: Mapping[str, Any]) -> bool:
    raw = str(job.get("apply_url") or job.get("source_url") or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _profile_for(candidate: CandidateSnapshot):
    roles = candidate.target_roles or PROFILE.target_roles
    skills = candidate.skills or PROFILE.skills
    preferred = candidate.preferred_locations or PROFILE.preferred_locations
    avoid = candidate.avoid_keywords or PROFILE.avoid_keywords
    title_terms = tuple(
        dict.fromkeys(
            term
            for role in roles
            for term in (
                role.lower(),
                role.lower().replace("software ", ""),
                role.lower().replace(" developer", ""),
            )
            if len(term) >= 3
        )
    )
    return replace(
        PROFILE,
        experience_years=max(0, int(candidate.experience_years)),
        location=candidate.location,
        skills=tuple(skills),
        target_roles=tuple(roles),
        preferred_locations=tuple(preferred),
        avoid_keywords=tuple(avoid),
        title_must_contain=title_terms or PROFILE.title_must_contain,
    )


def score_job(job: Mapping[str, Any], candidate: CandidateSnapshot) -> float:
    """Re-score a portal result using the database-backed candidate snapshot."""
    required = job.get("required_skills")
    if required is not None and not isinstance(required, list):
        required = list(required)
    raw = compute_match_score(
        str(job.get("title") or ""),
        str(job.get("description") or ""),
        str(job.get("location") or ""),
        required,
        profile=_profile_for(candidate),
    )
    # The legacy positive weights add up to 0.90. Normalize the new dashboard
    # score to a true 0-1 range while leaving the CLI scorer untouched.
    return round(min(max(raw / 0.90, 0.0), 1.0), 3)


def _skill_explanation(
    job: Mapping[str, Any], candidate: CandidateSnapshot
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    candidate_skills = {skill.strip().lower(): skill for skill in candidate.skills}
    required = job.get("required_skills") or ()
    if isinstance(required, str):
        required = [item.strip() for item in required.split(",") if item.strip()]
    required_skills = [str(item).strip() for item in required if str(item).strip()]
    if not required_skills:
        haystack = f"{job.get('title', '')} {job.get('description', '')}".lower()
        matched = tuple(
            original for normalized, original in candidate_skills.items() if normalized in haystack
        )
        return matched, ()
    matched = tuple(
        skill for skill in required_skills if skill.lower() in candidate_skills
    )
    missing = tuple(
        skill for skill in required_skills if skill.lower() not in candidate_skills
    )
    return matched, missing


def classify_job(
    job: Mapping[str, Any],
    candidate: CandidateSnapshot,
    *,
    already_applied: bool | None = None,
    connection_active: bool | None = None,
) -> ClassificationResult:
    """Classify without discarding a listing.

    ``already_applied`` and ``connection_active`` can be supplied by the DB/API
    layer.  If omitted, values embedded on the job or candidate snapshot are
    used.
    """
    warnings: list[str] = []
    blockers: list[str] = []
    title = str(job.get("title") or "")
    description = str(job.get("description") or "")
    company = str(job.get("company") or "")
    platform = str(job.get("platform") or "").lower()
    apply_mode = str(job.get("apply_mode") or "unknown").lower()
    score = score_job(job, candidate)

    if not _has_valid_url(job):
        blockers.append("missing_or_invalid_url")
    is_applied = bool(job.get("already_applied")) if already_applied is None else already_applied
    if is_applied:
        blockers.append("already_applied")
    if bool(job.get("expired")):
        blockers.append("expired_job")
    if _company_matches(company, candidate.hard_avoid_companies):
        blockers.append("hard_excluded_company")

    if score < candidate.min_match_score:
        warnings.append("low_match_score")
    profile = _profile_for(candidate)
    normalized_title = title.lower()
    if not any(term.lower() in normalized_title for term in profile.title_must_contain):
        warnings.append("title_mismatch")
    combined = f"{title} {description}"
    if _contains_any(combined, candidate.avoid_keywords):
        warnings.append("avoided_role_keyword")
    if _company_matches(company, candidate.avoid_companies):
        warnings.append("avoided_company")
    if (
        not candidate.allow_senior_titles
        and candidate.experience_years < 4
        and SENIOR_TITLE_RE.search(title)
    ):
        warnings.append("seniority_stretch")

    exp_min = job.get("experience_min")
    if exp_min not in (None, ""):
        try:
            if float(exp_min) > (
                candidate.experience_years + candidate.experience_tolerance_years
            ):
                warnings.append("experience_stretch")
        except (TypeError, ValueError):
            warnings.append("unknown_experience_requirement")

    days = job.get("posted_days_ago", -1)
    try:
        if int(days) > candidate.max_days_old:
            warnings.append("stale_job")
    except (TypeError, ValueError):
        warnings.append("unknown_posting_age")

    matched_skills, missing_skills = _skill_explanation(job, candidate)
    if missing_skills:
        warnings.append("missing_required_skills")

    if apply_mode == "external":
        warnings.append("external_application")
    elif apply_mode != "auto":
        warnings.append("unknown_application_flow")

    if not candidate.has_active_resume:
        blockers.append("missing_active_resume")
    connected = (
        platform in candidate.connected_platforms
        if connection_active is None
        else connection_active
    )
    if not connected:
        blockers.append("platform_not_connected")
    if apply_mode != "auto":
        blockers.append(
            "external_application" if apply_mode == "external" else "unknown_application_flow"
        )

    # Preserve order but remove duplicates for stable UI/tests.
    warnings = list(dict.fromkeys(warnings))
    blockers = list(dict.fromkeys(blockers))
    hard_exclusion = any(
        blocker in {"missing_or_invalid_url", "already_applied", "expired_job", "hard_excluded_company"}
        for blocker in blockers
    )
    if hard_exclusion:
        state = RecommendationState.EXCLUDED
    elif apply_mode == "external":
        state = RecommendationState.MANUAL_REQUIRED
    elif warnings:
        state = RecommendationState.NEEDS_REVIEW
    else:
        state = RecommendationState.RECOMMENDED

    return ClassificationResult(
        recommendation_state=state,
        automation_ready=not blockers,
        match_score=score,
        warnings=tuple(warnings),
        blockers=tuple(blockers),
        matched_skills=matched_skills,
        missing_skills=missing_skills,
    )


def classify_jobs(
    jobs: Iterable[Mapping[str, Any]], candidate: CandidateSnapshot
) -> list[dict[str, Any]]:
    classified: list[dict[str, Any]] = []
    for job in jobs:
        result = classify_job(job, candidate)
        classified.append({**dict(job), **result.to_dict()})
    classified.sort(key=lambda item: float(item.get("match_score") or 0), reverse=True)
    return classified


def apply_user_override(
    result: ClassificationResult,
    decision: UserDecision | str = UserDecision.APPLY_ANYWAY,
) -> ClassificationResult:
    """Apply an explicit relevance override without bypassing hard blockers."""
    decision = UserDecision(decision)
    if decision != UserDecision.APPLY_ANYWAY:
        return replace(result, user_decision=decision, user_override=False)
    if result.recommendation_state in {
        RecommendationState.EXCLUDED,
        RecommendationState.MANUAL_REQUIRED,
    }:
        return replace(result, user_decision=decision, user_override=True)
    return replace(
        result,
        recommendation_state=RecommendationState.RECOMMENDED,
        user_decision=decision,
        user_override=True,
    )


def preflight_bulk_selection(
    jobs: Iterable[Mapping[str, Any]], *, allow_overrides: bool = True
) -> dict[str, list[dict[str, Any]]]:
    """Split a UI selection into queueable and rejected records."""
    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw in jobs:
        job = dict(raw)
        ready = bool(job.get("automation_ready"))
        overridden = bool(job.get("user_override"))
        state = str(job.get("recommendation_state") or "")
        if ready and (
            state == RecommendationState.RECOMMENDED.value
            or (allow_overrides and overridden)
        ):
            eligible.append(job)
        else:
            reasons = list(job.get("blockers") or ())
            if not reasons and state != RecommendationState.RECOMMENDED.value:
                reasons.append("review_or_override_required")
            rejected.append({**job, "preflight_reasons": reasons})
    return {"eligible": eligible, "rejected": rejected}
