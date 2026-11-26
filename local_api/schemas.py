from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=255)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserRead(ORMModel):
    id: int
    email: EmailStr
    display_name: str
    is_active: bool
    created_at: datetime


class SkillInput(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    experience_months: int = Field(default=0, ge=0, le=720)
    proficiency: Literal["beginner", "intermediate", "advanced", "expert"] = "intermediate"
    last_used_year: int | None = Field(default=None, ge=1970, le=2200)
    is_primary: bool = False

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return " ".join(value.split())


class SkillRead(SkillInput, ORMModel):
    id: int


class WorkExperienceInput(BaseModel):
    company: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    employment_type: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date | None = None
    is_current: bool = False
    description: str | None = Field(default=None, max_length=20_000)


class WorkExperienceRead(WorkExperienceInput, ORMModel): id: int


class EducationInput(BaseModel):
    institution: str = Field(min_length=1, max_length=255)
    degree: str = Field(min_length=1, max_length=255)
    field_of_study: str | None = Field(default=None, max_length=255)
    start_year: int | None = Field(default=None, ge=1950, le=2200)
    end_year: int | None = Field(default=None, ge=1950, le=2200)
    grade: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=10_000)


class EducationRead(EducationInput, ORMModel): id: int


class CertificationInput(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    issuer: str | None = Field(default=None, max_length=255)
    issued_date: date | None = None
    expiry_date: date | None = None
    credential_url: str | None = Field(default=None, max_length=2048)


class CertificationRead(CertificationInput, ORMModel): id: int


class ProfileUpdate(BaseModel):
    phone: str | None = Field(default=None, max_length=64)
    headline: str | None = Field(default=None, max_length=255)
    summary: str | None = Field(default=None, max_length=20_000)
    location: str | None = Field(default=None, max_length=255)
    country: str | None = Field(default=None, max_length=128)
    employment_status: str | None = Field(default=None, max_length=64)
    total_experience_months: int | None = Field(default=None, ge=0, le=720)
    notice_period_days: int | None = Field(default=None, ge=0, le=730)
    current_ctc: Decimal | None = Field(default=None, ge=0)
    expected_ctc: Decimal | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=8)
    work_authorization: str | None = Field(default=None, max_length=255)
    requires_sponsorship: bool | None = None
    willing_to_relocate: bool | None = None
    remote_preference: str | None = Field(default=None, max_length=32)
    gender: str | None = Field(default=None, max_length=32)
    date_of_birth: date | None = None
    target_roles: list[str] | None = None
    preferred_locations: list[str] | None = None
    employment_types: list[str] | None = None
    avoided_companies: list[str] | None = None
    avoided_keywords: list[str] | None = None
    custom_answers: dict[str, Any] | None = None
    min_match_score: Decimal | None = Field(default=None, ge=0, le=1)
    experience_tolerance_months: int | None = Field(default=None, ge=0, le=120)


class ProfileRead(ProfileUpdate, ORMModel):
    id: int
    user_id: int
    skills: list[SkillRead] = Field(default_factory=list)
    work_experiences: list[WorkExperienceRead] = Field(default_factory=list)
    educations: list[EducationRead] = Field(default_factory=list)
    certifications: list[CertificationRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ResumeRead(ORMModel):
    id: int
    original_filename: str
    mime_type: str
    size_bytes: int
    checksum_sha256: str
    parse_status: str
    is_active: bool
    version: int
    created_at: datetime


class ConnectionRead(ORMModel):
    platform: str
    status: str
    account_label: str | None
    capabilities: dict[str, Any]
    last_verified_at: datetime | None
    expires_at: datetime | None
    last_error: str | None


class SearchRunCreate(BaseModel):
    keywords: list[str] = Field(min_length=1, max_length=20)
    platforms: list[str] = Field(min_length=1, max_length=8)
    location: str = Field(default="India", max_length=255)
    remote: bool = False
    max_age_days: int = Field(default=30, ge=1, le=365)
    min_score: Decimal = Field(default=Decimal("0"), ge=0, le=1)


class SearchRunRead(ORMModel):
    id: int; status: str; keywords: list[str]; platforms: list[str]; location: str; remote: bool
    max_age_days: int; min_score: Decimal; discovered_count: int; recommended_count: int
    error: str | None; created_at: datetime; started_at: datetime | None; finished_at: datetime | None


class JobRead(ORMModel):
    id: int; platform: str; title: str; company: str; location: str | None; salary: str | None
    description: str | None; source_url: str; external_apply_url: str | None; apply_mode: str
    match_score: Decimal; match_explanation: dict[str, Any]; experience_min: Decimal | None
    experience_max: Decimal | None; posted_days_ago: int | None; recommendation_state: str
    automation_ready: bool; warning_reasons: list[str]; user_override: bool
    user_decision: str | None; review_status: str; notes: str | None
    created_at: datetime; updated_at: datetime


class JobUpdate(BaseModel):
    user_override: bool | None = None
    user_decision: Literal["apply_anyway", "save", "dismiss", "clear"] | None = None
    review_status: str | None = Field(default=None, max_length=32)
    notes: str | None = Field(default=None, max_length=20_000)


class JobImportRequest(BaseModel):
    url: str = Field(min_length=8, max_length=4096)
    title: str | None = Field(default=None, max_length=512)
    company: str | None = Field(default=None, max_length=512)
    location: str | None = Field(default=None, max_length=512)
    description: str | None = Field(default=None, max_length=100_000)


class ApplicationBatchCreate(BaseModel):
    job_ids: list[int] = Field(min_length=1, max_length=100)
    resume_id: int | None = None
    headless: bool = True


class ApplicationBatchRead(ORMModel):
    id: int; resume_id: int; status: str; headless: bool; total_count: int
    completed_count: int; successful_count: int; attention_count: int; failed_count: int
    created_at: datetime; started_at: datetime | None; finished_at: datetime | None


class TaskRead(ORMModel):
    id: int; task_type: str; status: str; progress: dict[str, Any]; result: dict[str, Any]
    error: str | None; created_at: datetime
