"""Request/response DTOs (typed, separate from persistence models)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.ai.scenarios import ActionType, GeneratedBlockType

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


class OnboardingOrganizationRequest(BaseModel):
    token: str


class OnboardingOrganizationResponse(BaseModel):
    organization_slug: str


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


class CreateWorkspaceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    kind: Literal["organization", "cross_organization"] = "cross_organization"


class WorkspaceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    name: str
    owner_organization_id: uuid.UUID | None = None
    status: str


class InviteWorkspaceOrganizationRequest(BaseModel):
    organization_id: uuid.UUID
    can_read: bool = True
    can_write: bool = False
    can_assign: bool = False


class WorkspaceMemberResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    organization_name: str
    can_read: bool
    can_write: bool
    can_assign: bool


class InviteWorkspaceByEmailRequest(BaseModel):
    email: EmailStr
    organization_slug: str | None = None


class WorkspaceInvitationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    email: EmailStr
    invited_by: uuid.UUID | None = None
    token: str
    status: str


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
    department_id: uuid.UUID | None = None
    department_path: str | None = None


class InviteEmployeeRequest(BaseModel):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=128)
    last_name: str = Field(min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)
    # Legacy path string ('HQ/Engineering'); up to departments_max_depth
    # segments of 255 chars plus separators. department_id is canonical.
    department: str | None = Field(default=None, max_length=2559)
    department_id: uuid.UUID | None = None


class UpdateEmployeeRequest(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=128)
    last_name: str | None = Field(default=None, min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)
    status: Literal["pending", "active", "blocked"] | None = None
    # Presence with null unbinds the department; absence leaves it unchanged
    # (exclude_unset semantics in the controller).
    department_id: uuid.UUID | None = None


class UpdateMeRequest(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=128)
    last_name: str | None = Field(default=None, min_length=1, max_length=128)
    position: str | None = Field(default=None, max_length=128)


class PaginatedUsers(BaseModel):
    items: list[UserResponse]
    total: int
    limit: int
    offset: int


class AchievementLevelResponse(BaseModel):
    level: int
    title: str
    target: int
    progress: int
    progress_percent: int
    achieved: bool


class AchievementProgressResponse(BaseModel):
    id: str
    title: str
    description: str
    current_value: int
    current_rank: int | None
    unit: str
    earned_levels: int
    current_level: int
    next_level: int | None
    levels: list[AchievementLevelResponse]


class EmployeeAchievementsResponse(BaseModel):
    employee_id: uuid.UUID
    earned_levels: int
    total_levels: int
    achievements: list[AchievementProgressResponse]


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


# --- Departments ---


class DepartmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    path: str
    depth: int
    status: str
    direct_employees: int
    subtree_employees: int
    children_count: int
    created_at: datetime
    updated_at: datetime


class DepartmentTreeNode(BaseModel):
    department: DepartmentResponse
    children: list["DepartmentTreeNode"]


class CreateDepartmentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent_id: uuid.UUID | None = None


class UpdateDepartmentRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)


class MoveDepartmentRequest(BaseModel):
    new_parent_id: uuid.UUID | None = None


class PaginatedDepartments(BaseModel):
    items: list[DepartmentResponse]
    total: int
    limit: int
    offset: int


# --- Courses and lessons ---


class CreateCourseRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    workspace_id: uuid.UUID | None = None


class UpdateCourseRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)


class CourseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID | None = None
    title: str
    description: str | None
    created_at: datetime
    updated_at: datetime


class PaginatedCourses(BaseModel):
    items: list[CourseResponse]
    total: int
    limit: int
    offset: int


class LessonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    course_id: uuid.UUID | None
    workspace_id: uuid.UUID | None = None
    title: str
    description: str | None
    status: str
    tags: list[str]
    duration_seconds: int | None
    retry_on_incorrect: bool = False
    current_version_id: uuid.UUID | None


class CreateLessonRequest(BaseModel):
    course_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    retry_on_incorrect: bool = False


class UpdateLessonRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] | None = Field(default=None, max_length=20)
    retry_on_incorrect: bool | None = None


class AssignRoleRequest(BaseModel):
    role_code: Literal["admin", "employee", "methodist", "department_manager", "observer"]
    department_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    permissions: list[str] = Field(default_factory=list, max_length=32)


class BlockOrderRequest(BaseModel):
    block_ids: list[uuid.UUID] = Field(min_length=0, max_length=500)
    expected_version: int = Field(ge=1)


class BlockOrderResponse(BaseModel):
    blocks: list["BlockResponse"]
    version: int


class BlockRequest(BaseModel):
    type: Literal["text", "image", "video_link", "question_single", "question_multiple", "question_matching", "definition_card"]
    payload: dict[str, Any]


class BlockResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    position: int
    payload: dict[str, Any]


class LessonImageResponse(BaseModel):
    id: uuid.UUID
    mime_type: str
    size_bytes: int
    checksum: str
    url: str


class LessonVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version_number: int
    status: str
    title: str
    published_at: datetime | None
    draft_revision: int = 1
    retry_on_incorrect: bool = False


class PaginatedLessons(BaseModel):
    items: list[LessonResponse]
    total: int
    limit: int
    offset: int


# --- Lesson reviews ---


class SubmitReviewRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=5000)


class ReviewResponse(BaseModel):
    """Semi-anonymous review as seen by admin/methodist — no employee_id.

    ``extra="forbid"`` ensures any accidental inclusion of employee_id in the
    source dict causes a loud ValidationError rather than silent suppression.
    """
    model_config = ConfigDict(extra="forbid")

    id: str
    rating: int
    comment: str | None
    created_at: str | None
    updated_at: str | None


class PaginatedReviews(BaseModel):
    items: list[ReviewResponse]
    total: int
    limit: int
    offset: int


class ReviewSummaryResponse(BaseModel):
    lesson_id: str
    average_rating: float | None
    total_reviews: int
    distribution: dict[str, int]


class MyReviewResponse(BaseModel):
    """Employee's own review — includes lesson title."""
    id: str
    lesson_id: str
    lesson_title: str
    rating: int
    comment: str | None
    created_at: str | None
    updated_at: str | None


class PaginatedMyReviews(BaseModel):
    items: list[MyReviewResponse]
    total: int
    limit: int
    offset: int


# --- AI agent ---


class AiExecuteRequest(BaseModel):
    # What to do (see docs/AGENTS.md §21). Defaults to the free-form admin agent.
    action_type: ActionType = ActionType.AGENT
    # Required or optional depending on action_type (GET /ai/scenarios).
    prompt: str | None = Field(default=None, max_length=10000)
    # Optional; must be one of GET /ai/models. Admins only.
    model: str | None = Field(default=None, max_length=64)
    lesson_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    # generate_block only: which block to produce.
    block_type: GeneratedBlockType | None = None
    # Continue an earlier conversation (lesson_qa, analytics_qa, practice).
    conversation_id: uuid.UUID | None = None

    @field_validator("prompt")
    @classmethod
    def _blank_prompt_is_none(cls, v: str | None) -> str | None:
        return v if v is not None and v.strip() else None


class AiModelInfo(BaseModel):
    id: str
    # Subset of: text, documents, images
    capabilities: list[str]


class AiAttachmentLimits(BaseModel):
    max_files: int
    max_file_size_bytes: int
    image_extensions: list[str]
    document_extensions: list[str]


class AiModelsResponse(BaseModel):
    default: str
    models: list[AiModelInfo]
    attachments: AiAttachmentLimits


class AiActionLogResponse(BaseModel):
    turn: int
    tool_name: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    error: str | None
    created_at: str | None


class AiSessionResponse(BaseModel):
    id: str
    status: str
    model: str
    action_type: str
    conversation_id: str | None
    lesson_id: str | None
    prompt: str
    turns: int
    total_tokens: int
    summary: str | None
    error: str | None
    created_at: str | None
    completed_at: str | None


class AiSessionDetailResponse(BaseModel):
    id: str
    status: str
    model: str
    action_type: str
    conversation_id: str | None
    lesson_id: str | None
    prompt: str
    turns: int
    total_tokens: int
    summary: str | None
    error: str | None
    created_at: str | None
    completed_at: str | None
    actions: list[AiActionLogResponse]


class PaginatedAiSessions(BaseModel):
    items: list[AiSessionResponse]
    total: int
    limit: int
    offset: int


class AiScenarioInfo(BaseModel):
    action_type: str
    audience: Literal["admin", "any"]
    required: list[str]
    optional: list[str]
    attachments: bool
    conversational: bool


class AiScenariosResponse(BaseModel):
    scenarios: list[AiScenarioInfo]
    # Values of ``block_type`` accepted by generate_block.
    generated_block_types: list[str]


class AiProposalResponse(BaseModel):
    proposal_id: str
    session_id: str
    lesson_id: str
    action_type: str
    operation: Literal["replace_block", "add_block"]
    block_id: str | None
    block_type: str
    before: dict[str, Any] | None
    payload: dict[str, Any]
    status: Literal["pending", "applied", "rejected"]
    created_at: str | None
    resolved_at: str | None


class AiAppliedBlock(BaseModel):
    id: str
    type: str
    position: int


class AiProposalApplyResponse(BaseModel):
    proposal: AiProposalResponse
    block: AiAppliedBlock
    draft_revision: int | None


# --- In-app notifications ---


class NotificationResponse(BaseModel):
    id: str
    type: str
    title: str
    body: str
    data: dict[str, Any]
    read_at: str | None
    created_at: str | None


class PaginatedNotifications(BaseModel):
    items: list[NotificationResponse]
    total: int
    limit: int
    offset: int


class UnreadCountResponse(BaseModel):
    unread: int


# --- Assignments / attempts ---


class CreateAssignmentRequest(BaseModel):
    lesson_id: uuid.UUID | None = None
    course_id: uuid.UUID | None = None
    # Exactly one of employee_ids / department_ids must be provided; a
    # department is expanded into a snapshot of active subtree employees.
    employee_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=500)
    department_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=100)
    due_at: datetime | None = None
    is_required: bool = False

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "CreateAssignmentRequest":
        if (self.employee_ids is None) == (self.department_ids is None):
            raise ValueError(
                "Exactly one of employee_ids or department_ids must be provided"
            )
        if (self.lesson_id is None) == (self.course_id is None):
            raise ValueError("Exactly one of lesson_id or course_id must be provided")
        return self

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
    retried: bool = False


class NextBlockResponse(BaseModel):
    block_id: str
    type: str
    position: int
    payload: dict[str, Any]
    total_blocks: int


class ReviewBlockAnswer(BaseModel):
    answer_payload: dict[str, Any]
    is_correct: bool | None
    answered_at: str | None


class ReviewBlock(BaseModel):
    block_id: str
    type: str
    position: int
    payload: dict[str, Any]
    answer: ReviewBlockAnswer | None


class AttemptReviewResponse(BaseModel):
    attempt_id: str
    assignment_id: str
    status: str
    score_percent: int | None
    progress_percent: int
    started_at: str | None
    completed_at: str | None
    lesson_version_id: str
    blocks: list[ReviewBlock]


# --- Analytics / dashboard ---


class AdminDashboardResponse(BaseModel):
    active_employees: int
    lessons: int
    lessons_by_status: dict[str, int]
    assignments: int
    completed_assignments: int
    average_progress_percent: float
    departments: int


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


# --- Offline lesson packages ---


class OfflineManifestItem(BaseModel):
    assignment_id: str
    lesson_id: str
    lesson_version_id: str
    title: str
    description: str | None
    status: str
    is_required: bool
    due_at: str | None
    # Changes only when the downloadable content changes; compare with the stored copy.
    package_version: str
    package_url: str
    blocks_count: int
    resources_count: int
    downloadable_resources_count: int
    # Subset of: external_video, missing_resource
    limitations: list[str]
    json_bytes: int
    resources_bytes: int
    total_bytes: int


class OfflineManifestResponse(BaseModel):
    items: list[OfflineManifestItem]
    total: int
    limit: int
    offset: int
    generated_at: str


class OfflineResource(BaseModel):
    resource_id: str
    block_id: str
    kind: Literal["image", "external_video"]
    url: str | None
    mime_type: str | None
    size_bytes: int | None
    checksum_sha256: str | None
    provider: str | None
    offline_available: bool
    reason: Literal["external_provider", "missing"] | None


class OfflineBlock(BaseModel):
    id: str
    type: str
    position: int
    payload: dict[str, Any]


class OfflineAssignment(BaseModel):
    id: str
    status: str
    is_required: bool
    due_at: str | None


class OfflineLesson(BaseModel):
    id: str
    title: str
    description: str | None
    tags: list[str]
    duration_seconds: int | None
    retry_on_incorrect: bool


class OfflineVersion(BaseModel):
    id: str
    version_number: int
    published_at: str | None


class OfflinePackageResponse(BaseModel):
    package_version: str
    generated_at: str
    assignment: OfflineAssignment
    lesson: OfflineLesson
    version: OfflineVersion
    blocks: list[OfflineBlock]
    resources: list[OfflineResource]
    limitations: list[str]
    json_bytes: int
    resources_bytes: int
    total_bytes: int


# --- AI knowledge-base index ---


class AiIndexStatusResponse(BaseModel):
    enabled: bool
    embedding: str
    lessons: int
    versions_indexed: int
    chunks: int
    tasks_pending: int
    tasks_failed: int


class AiIndexRebuildResponse(BaseModel):
    enqueued: int


# --- "Ask the methodologist" ---


class AiEscalateRequest(BaseModel):
    # What the employee did not understand; optional.
    comment: str | None = Field(default=None, max_length=1000)


class AiEscalationLesson(BaseModel):
    id: str
    title: str | None
    url: str


class AiEscalationResponse(BaseModel):
    id: str
    message_id: str
    # queued = accepted, mail not delivered yet; sent = delivered to at least one
    # recipient; failed = SMTP gave up (the question stays in the journal).
    status: Literal["queued", "sent", "failed"]
    route: Literal["author", "admins"]
    recipients_count: int
    lesson: AiEscalationLesson | None
    comment: str | None
    created_at: str | None
    # True when this message had already been sent: nothing new was queued.
    duplicate: bool


class AiEscalationJournalItem(BaseModel):
    id: str
    message_id: str
    requester: str
    status: Literal["queued", "sent", "failed"]
    route: Literal["author", "admins"]
    recipients_count: int
    lesson: AiEscalationLesson | None
    question: str
    ai_answer: str
    origin: str | None
    comment: str | None
    created_at: str | None


class PaginatedAiEscalations(BaseModel):
    items: list[AiEscalationJournalItem]
    total: int
    limit: int
    offset: int
