"""Request/response DTOs (typed, separate from persistence models)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

PASSWORD_MIN = 8


def validate_password(v: str) -> str:
    if len(v) < PASSWORD_MIN:
        raise ValueError(f"Password must be at least {PASSWORD_MIN} characters")
    if not any(c.isdigit() for c in v) or not any(c.isalpha() for c in v):
        raise ValueError("Password must contain letters and digits")
    return v


# --- Auth ---


class RegisterRequest(BaseModel):
    organization_name: str = Field(min_length=2, max_length=255)
    admin_email: EmailStr
    admin_password: str
    admin_first_name: str = Field(min_length=1, max_length=128)
    admin_last_name: str = Field(min_length=1, max_length=128)

    _pw = field_validator("admin_password")(validate_password)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    organization_slug: str = Field(min_length=1, max_length=64)


class ActivateRequest(BaseModel):
    token: str
    password: str

    _pw = field_validator("password")(validate_password)


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class OrganizationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str


# --- Users ---


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    first_name: str
    last_name: str
    position: str | None = None
    status: str
    role_code: str


class InviteEmployeeRequest(BaseModel):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=128)
    last_name: str = Field(min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)
    department: str | None = Field(default=None, max_length=255)


class UpdateEmployeeRequest(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=128)
    last_name: str | None = Field(default=None, min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)
    status: Literal["pending", "active", "blocked"] | None = None


class UpdateMeRequest(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=128)
    last_name: str | None = Field(default=None, min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)


class PaginatedUsers(BaseModel):
    items: list[UserResponse]
    total: int
    limit: int
    offset: int


class CsvImportJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    total_rows: int
    created_rows: int
    skipped_rows: int
    error_rows: int


class CsvImportErrorItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    row_number: int
    field: str | None
    error_code: str
    error_message: str


class CsvImportJobDetailResponse(CsvImportJobResponse):
    errors: list[CsvImportErrorItem]


# --- Lessons ---


class LessonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str | None
    status: str
    tags: list[str]
    duration_seconds: int | None
    current_version_id: uuid.UUID | None


class CreateLessonRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=20)


class UpdateLessonRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] | None = Field(default=None, max_length=20)


class BlockRequest(BaseModel):
    type: Literal["text", "image", "video_link", "question_single", "definition_card"]
    payload: dict[str, Any]


class BlockResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    position: int
    payload: dict[str, Any]


class LessonVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version_number: int
    status: str
    title: str
    published_at: datetime | None


class PaginatedLessons(BaseModel):
    items: list[LessonResponse]
    total: int
    limit: int
    offset: int


# --- Assignments / attempts ---


class CreateAssignmentRequest(BaseModel):
    lesson_id: uuid.UUID
    employee_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    due_at: datetime | None = None
    is_required: bool = False

    @field_validator("due_at")
    @classmethod
    def _due_at_not_in_past(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("due_at must include a timezone (ISO 8601 UTC)")
        return v


class AssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_version_id: uuid.UUID
    due_at: datetime | None
    is_required: bool
    status: str


class PaginatedAssignments(BaseModel):
    items: list[AssignmentResponse]
    total: int
    limit: int
    offset: int


class AttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    assignment_id: uuid.UUID
    status: str
    progress_percent: int
    score_percent: int | None


class AnswerRequest(BaseModel):
    block_id: uuid.UUID
    answer_payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1, max_length=128)


class AnswerResponse(BaseModel):
    answer_id: str
    is_correct: bool | None
    duplicate: bool


class NextBlockResponse(BaseModel):
    block_id: str
    type: str
    position: int
    payload: dict[str, Any]
    total_blocks: int


# --- Analytics / dashboard ---


class AdminDashboardResponse(BaseModel):
    active_employees: int
    lessons: int
    lessons_by_status: dict[str, int]
    assignments: int
    completed_assignments: int
    average_progress_percent: float


class LeaderboardEntry(BaseModel):
    rank: int
    employee_id: str
    employee_name: str
    score_percent: int | None
    completed_lessons: int
    completed_at: str | None


# --- Subscriptions ---


class PlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    max_employees: int
    price_monthly_usd: int


class SubscriptionResponse(BaseModel):
    plan_code: str
    plan_name: str
    status: str
    max_employees: int | None
    started_at: str
    expires_at: str | None
