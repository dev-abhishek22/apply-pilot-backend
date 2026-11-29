from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, EmailStr, Field, PositiveInt, field_validator, model_validator


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


PageItem = TypeVar("PageItem")


class PaginatedResponse(BaseModel, Generic[PageItem]):
    items: list[PageItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    pages: int = Field(ge=0)


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=255)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    remember_me: bool = False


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


ResumeProfileBasicField = Literal[
    "phone",
    "headline",
    "summary",
    "location",
    "country",
    "total_experience_months",
]


class ResumeParsedContact(BaseModel):
    name: str | None = None
    email: EmailStr | None = None
    phone: str | None = None
    links: list[str] = Field(default_factory=list)


class ResumeProfileBasics(BaseModel):
    phone: str | None = Field(default=None, max_length=64)
    headline: str | None = Field(default=None, max_length=255)
    summary: str | None = Field(default=None, max_length=20_000)
    location: str | None = Field(default=None, max_length=255)
    country: str | None = Field(default=None, max_length=128)
    total_experience_months: int | None = Field(default=None, ge=0, le=720)


class ResumeWorkExperienceDraft(BaseModel):
    """A parsed work row that may need a missing company/title corrected."""

    company: str = Field(default="", max_length=255)
    title: str = Field(default="", max_length=255)
    employment_type: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date | None = None
    is_current: bool = False
    description: str | None = Field(default=None, max_length=20_000)


class ResumeProfileImportPreview(BaseModel):
    resume_id: int
    original_filename: str
    parse_status: str
    contact: ResumeParsedContact
    basics: ResumeProfileBasics
    skills: list[SkillInput] = Field(default_factory=list)
    work_experiences: list[ResumeWorkExperienceDraft] = Field(default_factory=list)
    educations: list[EducationInput] = Field(default_factory=list)
    certifications: list[CertificationInput] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ResumeProfileImportRequest(BaseModel):
    basic_fields: list[ResumeProfileBasicField] = Field(default_factory=list)
    skill_names: list[str] = Field(default_factory=list)
    work_experience_indexes: list[int] = Field(default_factory=list)
    education_indexes: list[int] = Field(default_factory=list)
    certification_indexes: list[int] = Field(default_factory=list)
    basic_overrides: ResumeProfileBasics | None = None
    skill_overrides: dict[str, SkillInput] = Field(default_factory=dict)
    work_experience_overrides: dict[int, WorkExperienceInput] = Field(default_factory=dict)
    education_overrides: dict[int, EducationInput] = Field(default_factory=dict)
    certification_overrides: dict[int, CertificationInput] = Field(default_factory=dict)

    @field_validator(
        "basic_fields",
        "skill_names",
        "work_experience_indexes",
        "education_indexes",
        "certification_indexes",
    )
    @classmethod
    def unique_selections(cls, value: list[Any]) -> list[Any]:
        marker = [str(item).casefold() for item in value]
        if len(marker) != len(set(marker)):
            raise ValueError("Selections must not contain duplicates")
        return value

    @field_validator(
        "work_experience_indexes", "education_indexes", "certification_indexes"
    )
    @classmethod
    def non_negative_indexes(cls, value: list[int]) -> list[int]:
        if any(item < 0 for item in value):
            raise ValueError("Selection indexes must be non-negative")
        return value

    @model_validator(mode="after")
    def overrides_must_be_selected(self):
        selected_basics = set(self.basic_fields)
        if self.basic_overrides:
            overridden = set(self.basic_overrides.model_dump(exclude_unset=True))
            if not overridden.issubset(selected_basics):
                raise ValueError("Basic overrides must also be selected")
        selected_skills = {item.casefold() for item in self.skill_names}
        if not {item.casefold() for item in self.skill_overrides}.issubset(selected_skills):
            raise ValueError("Skill overrides must also be selected")
        if not set(self.work_experience_overrides).issubset(self.work_experience_indexes):
            raise ValueError("Work experience overrides must also be selected")
        if not set(self.education_overrides).issubset(self.education_indexes):
            raise ValueError("Education overrides must also be selected")
        if not set(self.certification_overrides).issubset(self.certification_indexes):
            raise ValueError("Certification overrides must also be selected")
        return self


class ConnectionRead(ORMModel):
    platform: str
    status: str
    account_label: str | None
    capabilities: dict[str, Any]
    last_verified_at: datetime | None
    expires_at: datetime | None
    last_error: str | None


class CompanyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    website: str | None = Field(default=None, max_length=2048)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Company name is required")
        return cleaned


class CompanyRead(ORMModel):
    id: int
    name: str
    source: str
    website: str | None
    created_at: datetime
    updated_at: datetime


class CompanyImportRead(BaseModel):
    imported_count: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    total: int = Field(ge=0)


class SearchRunCreate(BaseModel):
    keywords: list[str] = Field(min_length=1, max_length=20)
    preferred_keywords: list[str] = Field(default_factory=list, max_length=30)
    excluded_keywords: list[str] = Field(default_factory=list, max_length=30)
    platforms: list[str] = Field(min_length=1, max_length=8)
    location: str = Field(default="India", max_length=255)
    remote: bool = False
    max_age_days: int = Field(default=30, ge=1, le=365)
    max_results: int = Field(default=100, ge=1, le=500)
    min_score: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    company_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    company_search_mode: Literal["targeted", "broad_filter"] = "targeted"

    @field_validator("preferred_keywords", "excluded_keywords")
    @classmethod
    def clean_technology_filters(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            value = " ".join(str(raw or "").split())
            if not value:
                continue
            if len(value) > 100:
                raise ValueError("Technology filters must be at most 100 characters")
            key = value.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(value)
        return cleaned

    @model_validator(mode="after")
    def validate_targeted_search_workload(self):
        company_count = len(set(self.company_ids))
        if self.company_search_mode == "broad_filter":
            if not company_count:
                raise ValueError(
                    "Broad company filtering requires at least one selected company"
                )
            return self
        if not company_count:
            return self
        if len(self.company_ids) > 20:
            raise ValueError(
                "Targeted company search supports at most 20 selected companies"
            )
        role_count = len(
            {
                " ".join(keyword.split()).casefold()
                for keyword in self.keywords
                if keyword.strip()
            }
        )
        platform_count = len(
            {
                platform.strip().casefold()
                for platform in self.platforms
                if platform.strip()
            }
        )
        combinations_per_platform = company_count * role_count
        if combinations_per_platform > 60:
            raise ValueError(
                "Targeted search is too large: use at most 60 unique "
                "company-role combinations per platform"
            )
        total_visits = combinations_per_platform * platform_count
        if total_visits > 180:
            raise ValueError(
                "Targeted search is too large: use at most 180 total "
                "company-role-platform query visits"
            )
        return self


class SearchRunRead(ORMModel):
    id: int; status: str; keywords: list[str]; platforms: list[str]; location: str; remote: bool
    preferred_keywords: list[str]
    excluded_keywords: list[str]
    target_companies: list[str]
    max_age_days: int; max_results: int; min_score: Decimal; discovered_count: int; recommended_count: int
    error: str | None; created_at: datetime; started_at: datetime | None; finished_at: datetime | None


class JobRead(ORMModel):
    id: int; platform: str; title: str; company: str; location: str | None; salary: str | None
    description: str | None; source_url: str; external_apply_url: str | None; apply_mode: str
    match_score: Decimal; match_explanation: dict[str, Any]; experience_min: Decimal | None
    experience_max: Decimal | None; posted_days_ago: int | None; recommendation_state: str
    automation_ready: bool; warning_reasons: list[str]; user_override: bool
    user_decision: str | None; review_status: str; notes: str | None
    first_seen_at: datetime; created_at: datetime; updated_at: datetime


class JobUpdate(BaseModel):
    user_override: bool | None = None
    user_decision: Literal["apply_anyway", "save", "dismiss", "clear"] | None = None
    review_status: str | None = Field(default=None, max_length=32)
    notes: str | None = Field(default=None, max_length=20_000)


class JobBulkStatusUpdate(BaseModel):
    job_ids: list[PositiveInt] = Field(min_length=1, max_length=100)
    action: Literal["dismiss", "restore"]

    @field_validator("job_ids")
    @classmethod
    def unique_job_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("Job selections must not contain duplicates")
        return value


class JobBulkStatusRead(BaseModel):
    updated_count: int = Field(ge=0)
    review_status: Literal["dismissed", "new"]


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
    approve_needs_review: bool = False


class ApplicationRetryRequest(BaseModel):
    acknowledge_uncertain: bool = False


class ApplicationBatchRead(ORMModel):
    id: int; resume_id: int; status: str; headless: bool; total_count: int
    completed_count: int; successful_count: int; attention_count: int; failed_count: int
    created_at: datetime; started_at: datetime | None; finished_at: datetime | None


class ApplicationBatchSummary(BaseModel):
    total_count: int = Field(ge=0)
    successful_count: int = Field(ge=0)
    attention_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    active_count: int = Field(ge=0)
    remaining_count: int = Field(ge=0)


class ApplicationBatchPage(PaginatedResponse[ApplicationBatchRead]):
    summary: ApplicationBatchSummary


class ApplicationActivityBatchRead(ApplicationBatchRead):
    pending_count: int = Field(ge=0)


class ApplicationActivityCurrentRead(BaseModel):
    event_id: int
    batch_item_id: int
    job_id: int
    status: str
    message: str | None = None
    platform: str
    title: str
    company: str
    location: str | None = None
    apply_url: str
    position: int = Field(ge=1)
    total: int = Field(ge=1)
    started_at: datetime


class ApplicationBatchActivityRead(BaseModel):
    batch: ApplicationActivityBatchRead | None = None
    current: ApplicationActivityCurrentRead | None = None
    queued_batch_count: int = Field(ge=0)


class ApplicationHistoryRead(BaseModel):
    id: str
    job_id: int | None = None
    job_title: str
    company: str
    platform: str
    apply_url: str
    status: str
    applied_at: datetime | None = None
    submitted_at: datetime | None = None
    confirmation: str | None = None
    error: str | None = None
    match_score: float | None = None
    resume_filename: str | None = None
    source: str


class FormAnswerRead(ORMModel):
    id: int
    user_id: int
    batch_id: int
    batch_item_id: int
    job_match_id: int
    platform: str
    question: str
    normalized_question: str
    answer: str | None = None
    answer_status: str
    field_type: str
    answer_source: str
    confidence: Decimal | None = None
    application_outcome: str
    attempt_number: int
    sequence_number: int
    review_status: str
    corrected_answer: str | None = None
    review_notes: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    job_title: str | None = None
    company: str | None = None
    job_url: str | None = None
    reuse_eligible: bool = True


class FormAnswerReviewUpdate(BaseModel):
    review_status: Literal["unreviewed", "approved", "corrected", "ignored"]
    corrected_answer: str | None = Field(default=None, max_length=10_000)
    review_notes: str | None = Field(default=None, max_length=10_000)

    @model_validator(mode="after")
    def require_correction(self):
        if self.review_status == "corrected" and not str(
            self.corrected_answer or ""
        ).strip():
            raise ValueError("A corrected answer is required")
        return self


class TaskRead(ORMModel):
    id: int; task_type: str; status: str; progress: dict[str, Any]; result: dict[str, Any]
    error: str | None; created_at: datetime
