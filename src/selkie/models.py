"""Pydantic v2 domain models for Selkie."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


class ScoreWeights(BaseModel):
    """Relative weights for the five job evaluation dimensions."""

    take_home_pay: float = 0.2
    enjoyability: float = 0.2
    travel_distance: float = 0.2
    privacy_odds: float = 0.2
    networking: float = 0.2


class UserPreferences(BaseModel):
    """Singleton user search, commute, pay, and scoring preferences."""

    id: int = 1
    home_address: str = ""
    home_lat: float | None = None
    home_lng: float | None = None
    min_drive_minutes: int = 0
    max_drive_minutes: int = 60
    min_hourly_pay: float = 15.0
    full_time_min_hourly_pay: float = 21.0
    min_hours_per_week: float = 10.0
    max_hours_per_week: float = 20.0
    min_monthly_take_home: float = 1100.0
    effective_tax_rate: float = 0.15
    dealbreakers: list[str] = Field(default_factory=list)
    title_dealbreakers: list[str] = Field(default_factory=list)
    search_terms: list[str] = Field(default_factory=list)
    score_weights: ScoreWeights = Field(default_factory=ScoreWeights)
    rank_pay_weight: float = 0.45
    rank_enjoy_weight: float = 0.35
    rank_commute_weight: float = 0.20
    updated_at: str | None = None


class AvoidZone(BaseModel):
    """Geographic zone to exclude or flag during job discovery."""

    id: int | None = None
    name: str
    address: str = ""
    lat: float
    lng: float
    radius_miles: float = 3.0
    radius_minutes: int = 8
    created_at: str | None = None


class ExperienceItem(BaseModel):
    """Work history entry in the master profile."""

    id: str = ""
    company: str
    title: str
    location: str = ""
    start_date: str = ""
    end_date: str = ""
    highlights: list[str] = Field(default_factory=list)


class ProjectItem(BaseModel):
    """Project entry in the master profile."""

    id: str = ""
    name: str
    url: str = ""
    summary: str = ""
    highlights: list[str] = Field(default_factory=list)


class EducationItem(BaseModel):
    """Education entry in the master profile."""

    id: str = ""
    institution: str
    area: str = ""
    degree: str = ""
    start_date: str = ""
    end_date: str = ""
    highlights: list[str] = Field(default_factory=list)


def _populate_item_ids(
    items: Sequence[ExperienceItem | ProjectItem | EducationItem],
    prefix: str,
) -> None:
    """Assign stable sequential IDs like exp-1 to any items with blank IDs."""
    used = {item.id for item in items if item.id}
    counter = 1
    for item in items:
        if not item.id:
            candidate = f"{prefix}-{counter}"
            while candidate in used:
                counter += 1
                candidate = f"{prefix}-{counter}"
            item.id = candidate
            used.add(candidate)
            counter += 1


def populate_profile_item_ids(profile: MasterProfile) -> MasterProfile:
    """Populate blank item IDs across experience, projects, and education."""
    _populate_item_ids(profile.experience, "exp")
    _populate_item_ids(profile.projects, "proj")
    _populate_item_ids(profile.education, "edu")
    return profile


class MasterProfile(BaseModel):
    """Singleton canonical candidate profile used for honest resume tailoring."""

    id: int = 1
    full_name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    summary: str = ""
    experience: list[ExperienceItem] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    availability_notes: str = ""
    honesty_rules: str = ""
    updated_at: str | None = None

    @model_validator(mode="after")
    def _ensure_item_ids(self) -> MasterProfile:
        populate_profile_item_ids(self)
        return self


class JobStatus(StrEnum):
    """Lifecycle states for a tracked job posting."""

    QUEUED = "queued"
    APPROVED = "approved"
    DRAFTING = "drafting"
    READY_TO_SUBMIT = "ready_to_submit"
    REJECTED = "rejected"
    APPLIED = "applied"
    INTERVIEWING = "interviewing"
    OFFER = "offer"
    ARCHIVED = "archived"


def is_web_url(url: str) -> bool:
    """Return True for http and https links that name a website."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        return parts.scheme in ("http", "https") and bool(host) and not any(map(str.isspace, host))
    except ValueError:
        return False


def url_key(url: str | None) -> str | None:
    """Return the form of a link used to spot duplicates: scheme and host ignore capitals."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.rstrip("/")
    return parts._replace(netloc=parts.netloc.lower()).geturl().rstrip("/")


_FULL_TIME_RE = re.compile(r"\bfull[\s_-]*time\b", re.IGNORECASE)
_PART_TIME_RE = re.compile(r"\bpart[\s_-]*time\b", re.IGNORECASE)
_FULL_TIME_JOB_RE = re.compile(
    r"\bfull[\s_-]*time\s+(?:position|role|job|opportunity)\b", re.IGNORECASE
)


class JobRecord(BaseModel):
    """Normalized job posting record stored in SQLite."""

    id: int | None = None
    external_id: str | None = None
    source_board: str | None = None
    title: str
    company: str | None = None
    company_domain: str | None = None
    url: str | None = None
    location_raw: str | None = None
    lat: float | None = None
    lng: float | None = None
    approx_location: bool = False
    employment_type: str | None = None
    hourly_min: float | None = None
    hourly_max: float | None = None
    hours_per_week_min: float | None = None
    hours_per_week_max: float | None = None
    missing_pay: bool = False
    missing_hours: bool = False
    weekly_gross_min: float | None = None
    weekly_gross_max: float | None = None
    monthly_net_min: float | None = None
    monthly_net_max: float | None = None
    drive_minutes: float | None = None
    avoid_zone_hit: str | None = None
    description: str | None = None
    ai_day_to_day: str | None = None
    ai_privacy_note: str | None = None
    ai_networking_note: str | None = None
    ai_requirements: str | None = None
    ai_people_score: int | None = None
    user_enjoyability: float | None = None
    ai_fit_score: float | None = None
    status: JobStatus = JobStatus.QUEUED
    created_at: str | None = None
    updated_at: str | None = None
    applied_at: str | None = None

    @field_validator("url")
    @classmethod
    def _web_links_only(cls, value: str | None) -> str | None:
        return value if value and is_web_url(value) else None

    @property
    def is_full_time(self) -> bool:
        emp_type = self.employment_type or ""
        if _FULL_TIME_RE.search(emp_type) and not _PART_TIME_RE.search(emp_type):
            return True
        hours = self.hours_per_week_min
        if hours is None:
            hours = self.hours_per_week_max
        if hours is not None:
            return hours >= 30.0
        text = self.description or ""
        return bool(
            not emp_type and _FULL_TIME_JOB_RE.search(text) and not _PART_TIME_RE.search(text)
        )


class RejectionInput(BaseModel):
    """Structured feedback captured when rejecting a job."""

    reason_tags: list[str] = Field(default_factory=list)
    note: str = ""


class RejectionRecord(BaseModel):
    """Persisted job rejection record with optional joined job metadata."""

    id: int | None = None
    job_id: int
    reason_tags: list[str] = Field(default_factory=list)
    note: str = ""
    created_at: str | None = None
    job_title: str | None = None
    company: str | None = None


class JobFilterResult(BaseModel):
    """Outcome of filtering a job against preferences and avoid zones."""

    accepted: bool
    rejection_reasons: list[str] = Field(default_factory=list)
    missing_pay: bool = False
    missing_hours: bool = False
    weekly_gross_min: float | None = None
    weekly_gross_max: float | None = None
    monthly_net_min: float | None = None
    monthly_net_max: float | None = None
    avoid_zone_hit: str | None = None


class EnrichmentResult(BaseModel):
    """Structured AI evaluation and initial rubric scores for a job."""

    ai_day_to_day: str
    ai_privacy_note: str
    ai_networking_note: str
    ai_requirements: str = "None listed (entry-level)."
    ai_people_score: int = 5
    ai_fit_score: float
    take_home_pay: float = 5.0
    enjoyability: float = 5.0
    travel_distance: float = 5.0
    privacy_odds: float = 5.0
    networking: float = 5.0
    notes: str = ""


class JobScoreInput(BaseModel):
    """Pre-application or post-interview rubric scores for a job."""

    phase: Literal["pre", "post"]
    take_home_pay: float
    enjoyability: float
    travel_distance: float
    privacy_odds: float
    networking: float
    weighted_total: float | None = None
    notes: str = ""
