from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger as SQLBigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base
from sqlalchemy.orm import DeclarativeBase


# MySQL uses BIGINT identifiers. SQLite only auto-increments a column declared
# exactly as INTEGER, so this variant keeps isolated tests fully representative.
BigInteger = SQLBigInteger().with_variant(Integer, "sqlite")


class LegacyBase(DeclarativeBase):
    """Read-only mappings for tables created and owned by tools.tracker."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)


class User(TimestampMixin, Base):
    __tablename__ = "app_users"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    profile: Mapped["CandidateProfile | None"] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")


class CandidateProfile(TimestampMixin, Base):
    __tablename__ = "candidate_profiles"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), unique=True, nullable=False)
    phone: Mapped[str | None] = mapped_column(String(64))
    headline: Mapped[str | None] = mapped_column(String(255))
    summary: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(255))
    country: Mapped[str | None] = mapped_column(String(128), default="India")
    employment_status: Mapped[str | None] = mapped_column(String(64))
    total_experience_months: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notice_period_days: Mapped[int | None] = mapped_column(Integer)
    current_ctc: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    expected_ctc: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(8), default="INR", nullable=False)
    work_authorization: Mapped[str | None] = mapped_column(String(255))
    requires_sponsorship: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    willing_to_relocate: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    remote_preference: Mapped[str | None] = mapped_column(String(32), default="any")
    gender: Mapped[str | None] = mapped_column(String(32))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    target_roles: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    preferred_locations: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    employment_types: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    avoided_companies: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    avoided_keywords: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    custom_answers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    min_match_score: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("0.500"), nullable=False)
    experience_tolerance_months: Mapped[int] = mapped_column(Integer, default=12, nullable=False)
    user: Mapped[User] = relationship(back_populates="profile")
    skills: Mapped[list["ProfileSkill"]] = relationship(cascade="all, delete-orphan")
    work_experiences: Mapped[list["WorkExperience"]] = relationship(cascade="all, delete-orphan")
    educations: Mapped[list["Education"]] = relationship(cascade="all, delete-orphan")
    certifications: Mapped[list["Certification"]] = relationship(cascade="all, delete-orphan")


class ProfileSkill(TimestampMixin, Base):
    __tablename__ = "profile_skills"
    __table_args__ = (UniqueConstraint("profile_id", "name", name="uq_profile_skill"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("candidate_profiles.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    experience_months: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    proficiency: Mapped[str] = mapped_column(String(32), default="intermediate", nullable=False)
    last_used_year: Mapped[int | None] = mapped_column(Integer)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class WorkExperience(TimestampMixin, Base):
    __tablename__ = "work_experiences"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("candidate_profiles.id", ondelete="CASCADE"), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    employment_type: Mapped[str | None] = mapped_column(String(64))
    location: Mapped[str | None] = mapped_column(String(255))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)


class Education(TimestampMixin, Base):
    __tablename__ = "educations"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("candidate_profiles.id", ondelete="CASCADE"), nullable=False)
    institution: Mapped[str] = mapped_column(String(255), nullable=False)
    degree: Mapped[str] = mapped_column(String(255), nullable=False)
    field_of_study: Mapped[str | None] = mapped_column(String(255))
    start_year: Mapped[int | None] = mapped_column(Integer)
    end_year: Mapped[int | None] = mapped_column(Integer)
    grade: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)


class Certification(TimestampMixin, Base):
    __tablename__ = "certifications"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("candidate_profiles.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    issuer: Mapped[str | None] = mapped_column(String(255))
    issued_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    credential_url: Mapped[str | None] = mapped_column(Text)


class Resume(TimestampMixin, Base):
    __tablename__ = "resumes"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(512), nullable=False)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    parse_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __table_args__ = (Index("idx_resumes_user_active", "user_id", "is_active"),)


class PlatformConnection(TimestampMixin, Base):
    __tablename__ = "platform_connections"
    __table_args__ = (UniqueConstraint("user_id", "platform", name="uq_user_platform"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="not_connected", nullable=False)
    account_label: Mapped[str | None] = mapped_column(String(255))
    session_path: Mapped[str | None] = mapped_column(Text)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)


class TargetCompany(TimestampMixin, Base):
    __tablename__ = "target_companies"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "normalized_name", name="uq_user_target_company"
        ),
        Index("idx_target_companies_user_name", "user_id", "normalized_name"),
    )
    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), default="custom", nullable=False
    )
    website: Mapped[str | None] = mapped_column(String(2048))


class SearchRun(TimestampMixin, Base):
    __tablename__ = "search_runs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    keywords: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    preferred_keywords: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    excluded_keywords: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    platforms: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    target_companies: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    location: Mapped[str] = mapped_column(String(255), default="India", nullable=False)
    remote: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_age_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    max_results: Mapped[int] = mapped_column(
        Integer,
        default=100,
        server_default="100",
        nullable=False,
    )
    min_score: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=0, nullable=False)
    discovered_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    recommended_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)


class JobMatch(TimestampMixin, Base):
    __tablename__ = "job_matches"
    __table_args__ = (
        UniqueConstraint("user_id", "url_hash", name="uq_user_job_url"),
        Index("idx_job_user_state_score", "user_id", "recommendation_state", "match_score"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    search_run_id: Mapped[int | None] = mapped_column(ForeignKey("search_runs.id", ondelete="SET NULL"))
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    company: Mapped[str] = mapped_column(String(512), nullable=False)
    location: Mapped[str | None] = mapped_column(String(512))
    salary: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    external_apply_url: Mapped[str | None] = mapped_column(Text)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    apply_mode: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    match_score: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=0, nullable=False)
    match_explanation: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    experience_min: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    experience_max: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    posted_days_ago: Mapped[int | None] = mapped_column(Integer)
    recommendation_state: Mapped[str] = mapped_column(String(32), default="needs_review", nullable=False)
    automation_ready: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    warning_reasons: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    user_override: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    user_decision: Mapped[str | None] = mapped_column(String(32))
    review_status: Mapped[str] = mapped_column(String(32), default="new", nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)


class ApplicationBatch(TimestampMixin, Base):
    __tablename__ = "application_batches"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    resume_id: Mapped[int] = mapped_column(ForeignKey("resumes.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    headless: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    total_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    successful_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attention_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class ApplicationBatchItem(TimestampMixin, Base):
    __tablename__ = "application_batch_items"
    __table_args__ = (UniqueConstraint("batch_id", "job_match_id", name="uq_batch_job"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("application_batches.id", ondelete="CASCADE"), nullable=False)
    job_match_id: Mapped[int] = mapped_column(ForeignKey("job_matches.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    confirmation: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class ApplicationEvent(Base):
    __tablename__ = "application_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    batch_item_id: Mapped[int] = mapped_column(ForeignKey("application_batch_items.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    event_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)


class ApplicationFormAnswer(TimestampMixin, Base):
    """One non-sensitive answer filled during an automated application attempt."""

    __tablename__ = "application_form_answers"
    __table_args__ = (
        Index("idx_form_answers_user_created", "user_id", "created_at"),
        Index(
            "idx_form_answers_user_question",
            "user_id",
            "normalized_question",
        ),
        Index("idx_form_answers_batch_item", "batch_item_id"),
    )
    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("application_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    batch_item_id: Mapped[int] = mapped_column(
        ForeignKey("application_batch_items.id", ondelete="CASCADE"),
        nullable=False,
    )
    job_match_id: Mapped[int] = mapped_column(
        ForeignKey("job_matches.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_question: Mapped[str] = mapped_column(String(512), nullable=False)
    answer: Mapped[str | None] = mapped_column(Text)
    answer_status: Mapped[str] = mapped_column(
        String(32), default="answered", nullable=False
    )
    field_type: Mapped[str] = mapped_column(
        String(32), default="unknown", nullable=False
    )
    answer_source: Mapped[str] = mapped_column(
        String(64), default="automation", nullable=False
    )
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    application_outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False)
    review_status: Mapped[str] = mapped_column(
        String(32), default="unreviewed", nullable=False
    )
    corrected_answer: Mapped[str | None] = mapped_column(Text)
    review_notes: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)


class AutomationTask(TimestampMixin, Base):
    __tablename__ = "automation_tasks"
    __table_args__ = (Index("idx_tasks_status_available", "status", "available_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    progress: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class LegacyJob(LegacyBase):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    platform: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(512))
    company: Mapped[str] = mapped_column(String(512))
    location: Mapped[str | None] = mapped_column(String(512))
    salary: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str] = mapped_column(Text)
    external_apply_url: Mapped[str | None] = mapped_column(Text)
    apply_mode: Mapped[str] = mapped_column(String(32))
    match_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 3))
    experience_min: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    experience_max: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    posted_days_ago: Mapped[int | None] = mapped_column(Integer)
    review_status: Mapped[str] = mapped_column(String(32))


class LegacyApplication(LegacyBase):
    __tablename__ = "applications"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job_title: Mapped[str] = mapped_column(String(512))
    company: Mapped[str] = mapped_column(String(512))
    platform: Mapped[str] = mapped_column(String(64))
    apply_url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    applied_at: Mapped[datetime] = mapped_column(DateTime)
    confirmation: Mapped[str | None] = mapped_column(Text)
    match_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 3))
