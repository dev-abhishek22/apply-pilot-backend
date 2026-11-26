"""
Candidate profile definition and job relevance matching logic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher


@dataclass(frozen=True)
class CandidateProfile:
    """
    Default candidate profile - Backend Software Engineer.
    Users override these values via ~/.job-apply-mcp/config.json
    """
    title: str = "Backend Software Engineer"
    experience_years: int = 2
    location: str = "India"
    preferred_locations: tuple[str, ...] = (
        "Remote",
        "Gurgaon",
        "Gurugram",
        "Delhi NCR",
        "Delhi",
        "Noida",
        "Bengaluru",
        "Hyderabad",
        "Pune",
        "Mumbai",
        "Chennai",
        "India",
        "Worldwide",
    )
    skills: tuple[str, ...] = (
        "Node.js",
        "NestJS",
        "Express.js",
        "JavaScript",
        "TypeScript",
        "Python",
        "REST APIs",
        "Microservices",
        "System Design",
        "MySQL",
        "MongoDB",
        "Redis",
        "Elasticsearch",
        "SQLAlchemy",
        "BullMQ",
        "RBAC",
        "AWS",
        "Docker",
        "Nginx",
        "PM2",
        "Linux",
        "Grafana",
        "RAG",
        "Vector Search",
        "Qdrant",
        "ETL Pipelines",
        "Web Scraping",
    )
    target_roles: tuple[str, ...] = (
        "Backend Software Engineer",
        "Software Engineer",
        "Full Stack Software Engineer",
        "Full Stack Developer",
        "Backend Engineer",
        "Backend Developer",
        "Node.js Developer",
        "NestJS Developer",
        "Python Backend Developer",
        "API Developer",
    )
    default_search_keywords: tuple[str, ...] = (
        "Backend Software Engineer",
        "Software Engineer Backend",
        "Full Stack Software Engineer",
        "Backend Engineer",
        "Node.js Developer",
        "NestJS Developer",
        "Python Backend Developer",
    )
    # Hard title gate: a job's title must contain at least one of these
    # substrings to be considered at all, regardless of skill-overlap score.
    # This stops loosely-related roles (Data Engineer, Backend Developer,
    # IT helpdesk "Systems Engineer") from slipping through on fuzzy score
    # alone just because their descriptions mention overlapping tools.
    title_must_contain: tuple[str, ...] = (
        "software engineer",
        "full stack engineer",
        "full stack developer",
        "fullstack engineer",
        "fullstack developer",
        "backend engineer",
        "backend developer",
        "node.js developer",
        "nodejs developer",
        "nestjs developer",
        "python developer",
        "api developer",
        "sde",
    )
    avoid_keywords: tuple[str, ...] = (
        "android",
        "ios",
        "swift",
        "kotlin",
        "flutter",
        "data scientist",
        "devops engineer",
        "site reliability engineer",
        "sre engineer",
        "pytorch training",
        "tensorflow training",
        "deep learning researcher",
        "end-user support",
        "end user support",
        "helpdesk",
        "help desk",
        "desktop support",
        "service desk",
        "geographic information system",
        "noc technician",
        "l1 support",
        "l2 support",
    )


PROFILE = CandidateProfile()


def _normalize(text: str) -> str:
    """Lower-case, collapse whitespace, strip punctuation."""
    return re.sub(r"[^a-z0-9 /+#]", " ", text.lower()).strip()


def _fuzzy_ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _token_overlap(tokens_a: set[str], tokens_b: set[str]) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a)


def compute_match_score(
    job_title: str,
    job_description: str,
    job_location: str,
    required_skills: list[str] | None = None,
    profile: CandidateProfile = PROFILE,
) -> float:
    """
    Return a 0.0-1.0 relevance score for a job against the candidate profile.

    Scoring weights:
        - Role match    : 35%
        - Skill overlap : 40%
        - Location match: 15%
        - Avoid penalty : 10% (subtracted)
    """
    norm_title = _normalize(job_title)
    norm_desc = _normalize(job_description)
    combined_text = f"{norm_title} {norm_desc}"

    # --- Role match (35%) ---
    role_scores: list[float] = []
    for role in profile.target_roles:
        norm_role = _normalize(role)
        # direct substring check
        if norm_role in norm_title:
            role_scores.append(1.0)
        else:
            role_scores.append(_fuzzy_ratio(norm_role, norm_title))
    role_score = max(role_scores) if role_scores else 0.0

    # --- Skill overlap (40%) ---
    profile_skills_norm = {_normalize(s) for s in profile.skills}
    if required_skills:
        job_skills_norm = {_normalize(s) for s in required_skills}
        skill_score = _token_overlap(job_skills_norm, profile_skills_norm)
    else:
        # fall back to checking how many profile skills appear in description
        matched = sum(1 for s in profile_skills_norm if s in combined_text)
        skill_score = min(matched / max(len(profile_skills_norm) * 0.3, 1), 1.0)

    # --- Location match (15%) ---
    norm_location = _normalize(job_location)
    location_score = 0.0
    accepts_anywhere = any(
        _normalize(loc) in {"worldwide", "international", "anywhere"}
        for loc in profile.preferred_locations
    )
    if accepts_anywhere or "remote" in norm_location:
        location_score = 1.0
    else:
        for loc in profile.preferred_locations:
            if _normalize(loc) in norm_location:
                location_score = 1.0
                break
        if location_score == 0.0 and "india" in norm_location:
            location_score = 1.0

    # --- Avoid penalty (10%) ---
    avoid_penalty = 0.0
    for kw in profile.avoid_keywords:
        if _normalize(kw) in combined_text:
            avoid_penalty = 1.0
            break

    score = (
        0.35 * role_score
        + 0.40 * skill_score
        + 0.15 * location_score
        - 0.10 * avoid_penalty
    )
    return round(max(0.0, min(score, 1.0)), 3)


def should_exclude(
    job_title: str,
    job_description: str,
    required_skills: list[str] | None = None,
    profile: CandidateProfile = PROFILE,
) -> bool:
    """Return True if the job is in an excluded category."""
    combined = _normalize(f"{job_title} {job_description}")
    for kw in profile.avoid_keywords:
        if _normalize(kw) in combined:
            return True
    return False


def title_is_relevant(job_title: str, profile: CandidateProfile = PROFILE) -> bool:
    """
    Hard gate: the job title must contain at least one of the candidate's
    target-role substrings. Applied before scoring so loosely-related roles
    can't pass just by scoring well on skill overlap.
    """
    norm = _normalize(job_title)
    return any(kw in norm for kw in profile.title_must_contain)
