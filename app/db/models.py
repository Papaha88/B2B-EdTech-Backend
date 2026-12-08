"""All ORM models (PostgreSQL is the source of truth)."""

import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import (
    AIAttachmentKind,
    AIMessageRole,
    AIPermissionMode,
    AIPiiScopeType,
    AIRunStatus,
    AssignmentStatus,
    AttemptStatus,
    Base,
    BlockType,
    CalendarEventStatus,
    CalendarEventType,
    CreatedAt,
    DepartmentStatus,
    EmailStatus,
    GoogleAccountStatus,
    ImportStatus,
    InvitationStatus,
    KBAccessLevel,
    KBDocumentKind,
    KBFileRole,
    KBLinkOrigin,
    KBProposalStatus,
    KBSpaceKind,
    KBSubjectType,
    KBVersionReason,
    LessonStatus,
    OrganizationStatus,
    OutboxStatus,
    RsvpStatus,
    SubscriptionStatus,
    Timestamps,
    UserStatus,
    UUIDPk,
    WorkspaceKind,
    WorkspaceStatus,
    str_enum,
    utcnow,
)

# --------------------------------------------------------------------------- tenancy


class Organization(UUIDPk, Timestamps, Base):
    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint(
            "max_departments_per_employee IS NULL OR max_departments_per_employee > 0",
            name="max_departments_per_employee_positive",
        ),
        CheckConstraint(
            "max_projects_per_employee IS NULL OR max_projects_per_employee > 0",
            name="max_projects_per_employee_positive",
        ),
    )

    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    max_departments_per_employee: Mapped[int | None] = mapped_column(Integer)
    max_projects_per_employee: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[OrganizationStatus] = mapped_column(
        str_enum(OrganizationStatus, "organization_status"), default=OrganizationStatus.active
    )


class Workspace(UUIDPk, Timestamps, Base):
    __tablename__ = "workspaces"
    __table_args__ = (UniqueConstraint("owner_organization_id", "name"),)

    kind: Mapped[WorkspaceKind] = mapped_column(str_enum(WorkspaceKind, "workspace_kind"))
    name: Mapped[str] = mapped_column(String(255))
    owner_organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[WorkspaceStatus] = mapped_column(
        str_enum(WorkspaceStatus, "workspace_status"), default=WorkspaceStatus.active
    )


class WorkspaceMember(UUIDPk, CreatedAt, Base):
    __tablename__ = "workspace_members"
    __table_args__ = (UniqueConstraint("workspace_id", "organization_id"),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    can_read: Mapped[bool] = mapped_column(Boolean, default=True)
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    can_assign: Mapped[bool] = mapped_column(Boolean, default=False)


class WorkspaceInvitation(UUIDPk, CreatedAt, Base):
    __tablename__ = "workspace_invitations"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    email: Mapped[str] = mapped_column(String(320))
    organization_slug: Mapped[str | None] = mapped_column(String(64))
    can_read: Mapped[bool] = mapped_column(Boolean, default=True)
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    can_assign: Mapped[bool] = mapped_column(Boolean, default=False)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[InvitationStatus] = mapped_column(
        str_enum(InvitationStatus, "invitation_status"), default=InvitationStatus.pending
    )
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    accepted_organization_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL")
    )


class Plan(UUIDPk, Base):
    __tablename__ = "plans"

    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    max_employees: Mapped[int] = mapped_column(Integer)
    price_monthly_usd: Mapped[int | None] = mapped_column(Integer)
    price_monthly_rub: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # standard AI provider: requests per day (NULL = unlimited), counted per employee or per company
    ai_requests_per_day: Mapped[int | None] = mapped_column(Integer, default=10, server_default="10")
    ai_quota_per_employee: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # may the company connect its own OpenAI-compatible endpoint (BYOK)
    ai_custom_provider: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))


class Subscription(UUIDPk, Timestamps, Base):
    __tablename__ = "subscriptions"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), unique=True
    )
    plan_code: Mapped[str] = mapped_column(ForeignKey("plans.code"))
    status: Mapped[SubscriptionStatus] = mapped_column(
        str_enum(SubscriptionStatus, "subscription_status"), default=SubscriptionStatus.active
    )
    started_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    expires_at: Mapped[datetime | None]


# --------------------------------------------------------------------------- people


class Role(UUIDPk, Base):
    __tablename__ = "roles"

    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(64))


class Department(UUIDPk, Timestamps, Base):
    __tablename__ = "departments"
    __table_args__ = (
        Index(
            "uq_departments_sibling_name",
            "organization_id",
            "parent_id",
            func.lower(text("name")),
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "ix_departments_org_path", "organization_id", "path", postgresql_ops={"path": "text_pattern_ops"}
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="RESTRICT"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    head_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    path: Mapped[str] = mapped_column(Text)
    depth: Mapped[int] = mapped_column(Integer)
    status: Mapped[DepartmentStatus] = mapped_column(
        str_enum(DepartmentStatus, "department_status"), default=DepartmentStatus.active
    )


class User(UUIDPk, Timestamps, Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("email"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    email: Mapped[str] = mapped_column(String(320))
    first_name: Mapped[str] = mapped_column(String(128))
    last_name: Mapped[str] = mapped_column(String(128))
    position: Mapped[str | None] = mapped_column(String(128))
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="RESTRICT"), index=True
    )
    password_hash: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[UserStatus] = mapped_column(
        str_enum(UserStatus, "user_status"), default=UserStatus.pending
    )
    role_code: Mapped[str] = mapped_column(ForeignKey("roles.code"), default="employee")
    last_login_at: Mapped[datetime | None]

    grants: Mapped[list[UserRoleAssignment]] = relationship(
        back_populates="user",
        foreign_keys="UserRoleAssignment.user_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class AccountErasure(UUIDPk, CreatedAt, Base):
    __tablename__ = "account_erasures"
    __table_args__ = (
        Index("ix_account_erasures_pending", "created_at", postgresql_where=text("completed_at IS NULL")),
    )

    attachment_keys: Mapped[list[str]]
    kb_file_keys: Mapped[list[str]] = mapped_column(default=list, server_default=text("'[]'::jsonb"))
    run_ids: Mapped[list[str]]
    completed_at: Mapped[datetime | None]


class DepartmentMembership(UUIDPk, CreatedAt, Base):
    __tablename__ = "department_memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "department_id"),
        Index("ix_department_memberships_org_user", "organization_id", "user_id"),
        Index("ix_department_memberships_org_department", "organization_id", "department_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    department_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"))


class UserRoleAssignment(UUIDPk, CreatedAt, Base):
    __tablename__ = "user_role_assignments"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "role_code", "department_id", "workspace_id", postgresql_nulls_not_distinct=True
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role_code: Mapped[str] = mapped_column(ForeignKey("roles.code"))
    department_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"))
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    permissions: Mapped[list[str]] = mapped_column(JSONB, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    user: Mapped[User] = relationship(back_populates="grants", foreign_keys=[user_id])


class OnboardingToken(UUIDPk, CreatedAt, Base):
    __tablename__ = "onboarding_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class EmailVerificationChallenge(UUIDPk, CreatedAt, Base):
    __tablename__ = "email_verification_challenges"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    used_at: Mapped[datetime | None]

    user: Mapped[User] = relationship()


class CsvImportJob(UUIDPk, Timestamps, Base):
    __tablename__ = "csv_import_jobs"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    filename: Mapped[str | None] = mapped_column(String(255))
    content: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    status: Mapped[ImportStatus] = mapped_column(
        str_enum(ImportStatus, "import_status"), default=ImportStatus.pending, index=True
    )
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    created_rows: Mapped[int] = mapped_column(Integer, default=0)
    skipped_rows: Mapped[int] = mapped_column(Integer, default=0)
    error_rows: Mapped[int] = mapped_column(Integer, default=0)
    error_summary: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class CsvImportError(UUIDPk, Base):
    __tablename__ = "csv_import_errors"

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("csv_import_jobs.id", ondelete="CASCADE"), index=True
    )
    row_number: Mapped[int] = mapped_column(Integer)
    field: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str] = mapped_column(String(64))
    error_message: Mapped[str] = mapped_column(Text)


# --------------------------------------------------------------------------- content


class Course(UUIDPk, Timestamps, Base):
    __tablename__ = "courses"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="SET NULL"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Lesson(UUIDPk, Timestamps, Base):
    __tablename__ = "lessons"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="SET NULL"), index=True
    )
    course_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("courses.id", ondelete="RESTRICT"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    retry_on_incorrect: Mapped[bool] = mapped_column(Boolean, default=False)
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[LessonStatus] = mapped_column(
        str_enum(LessonStatus, "lesson_status"), default=LessonStatus.draft
    )
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lesson_versions.id", ondelete="SET NULL", use_alter=True)
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class LessonVersion(UUIDPk, Timestamps, Base):
    __tablename__ = "lesson_versions"
    __table_args__ = (
        UniqueConstraint("lesson_id", "version_number"),
        Index(
            "uq_lesson_versions_one_published",
            "lesson_id",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
    )

    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"))
    version_number: Mapped[int] = mapped_column(Integer)
    draft_revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[LessonStatus] = mapped_column(
        str_enum(LessonStatus, "lesson_version_status"), default=LessonStatus.draft
    )
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    retry_on_incorrect: Mapped[bool] = mapped_column(Boolean, default=False)
    published_at: Mapped[datetime | None]


class Block(UUIDPk, CreatedAt, Base):
    __tablename__ = "blocks"
    __table_args__ = (UniqueConstraint("lesson_version_id", "position"),)

    lesson_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("lesson_versions.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[BlockType] = mapped_column(str_enum(BlockType, "block_type"))
    position: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class Asset(UUIDPk, CreatedAt, Base):
    __tablename__ = "assets"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    mime_type: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


# --------------------------------------------------------------------------- learning


class Project(UUIDPk, Timestamps, Base):
    __tablename__ = "projects"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    manager_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    archived_at: Mapped[datetime | None]


class ProjectMember(UUIDPk, CreatedAt, Base):
    __tablename__ = "project_members"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id"),
        CheckConstraint("access_level IN ('reader', 'editor', 'responsible')", name="access_level"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    access_level: Mapped[str] = mapped_column(String(16), default="reader")


class ProjectTask(UUIDPk, Timestamps, Base):
    __tablename__ = "project_tasks"
    __table_args__ = (
        CheckConstraint("status IN ('backlog', 'ready', 'in_progress', 'in_review', 'done')", name="status"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(16), default="backlog")
    due_at: Mapped[datetime | None]


class ProjectTaskAssignee(UUIDPk, Base):
    __tablename__ = "project_task_assignees"
    __table_args__ = (UniqueConstraint("task_id", "user_id"),)

    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project_tasks.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))


class ProjectTaskDependency(UUIDPk, CreatedAt, Base):
    __tablename__ = "project_task_dependencies"
    __table_args__ = (
        UniqueConstraint("task_id", "depends_on_task_id"),
        CheckConstraint("task_id <> depends_on_task_id", name="not_self"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project_tasks.id", ondelete="CASCADE"), index=True)
    depends_on_task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project_tasks.id", ondelete="CASCADE"), index=True
    )


class ProjectLearning(UUIDPk, CreatedAt, Base):
    __tablename__ = "project_learning"
    __table_args__ = (UniqueConstraint("project_id", "assignment_id"),)

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    assignment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assignments.id", ondelete="CASCADE"))


class Assignment(UUIDPk, Timestamps, Base):
    __tablename__ = "assignments"
    __table_args__ = (
        UniqueConstraint("employee_id", "lesson_id", "lesson_version_id"),
        Index("ix_assignments_org_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"), index=True)
    lesson_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson_versions.id", ondelete="CASCADE"))
    course_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("courses.id", ondelete="SET NULL"))
    source_department_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL")
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    due_at: Mapped[datetime | None]
    is_required: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[AssignmentStatus] = mapped_column(
        str_enum(AssignmentStatus, "assignment_status"), default=AssignmentStatus.assigned
    )
    completed_at: Mapped[datetime | None]


class Attempt(UUIDPk, Base):
    __tablename__ = "attempts"
    __table_args__ = (
        Index(
            "uq_attempts_one_in_progress",
            "assignment_id",
            unique=True,
            postgresql_where=text("status = 'in_progress'"),
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), index=True
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    lesson_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson_versions.id", ondelete="CASCADE"))
    status: Mapped[AttemptStatus] = mapped_column(
        str_enum(AttemptStatus, "attempt_status"), default=AttemptStatus.in_progress
    )
    progress_percent: Mapped[int] = mapped_column(Integer, default=0)
    score_percent: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    completed_at: Mapped[datetime | None]


class AttemptAnswer(UUIDPk, Base):
    __tablename__ = "attempt_answers"
    __table_args__ = (
        UniqueConstraint("attempt_id", "block_id"),
        UniqueConstraint("attempt_id", "idempotency_key"),
    )

    attempt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("attempts.id", ondelete="CASCADE"))
    block_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("blocks.id", ondelete="CASCADE"))
    answer_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_correct: Mapped[bool | None] = mapped_column(Boolean)
    answered_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    idempotency_key: Mapped[str] = mapped_column(String(128))


class LessonReview(UUIDPk, Timestamps, Base):
    __tablename__ = "lesson_reviews"
    __table_args__ = (
        UniqueConstraint("lesson_id", "employee_id"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating_range"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"), index=True)
    lesson_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson_versions.id", ondelete="CASCADE"))
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    rating: Mapped[int] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text)


class AchievementAward(Base):
    __tablename__ = "achievement_awards"
    __table_args__ = (UniqueConstraint("employee_id", "achievement_id", "level"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    achievement_id: Mapped[str] = mapped_column(String(64))
    level: Mapped[int] = mapped_column(Integer)
    awarded_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)


# --------------------------------------------------------------------------- notifications


class Notification(UUIDPk, CreatedAt, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("event_id", "user_id"),
        Index("ix_notifications_user_read", "user_id", "read_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    event_id: Mapped[uuid.UUID] = mapped_column()
    read_at: Mapped[datetime | None]


class NotificationTemplate(UUIDPk, Timestamps, Base):
    __tablename__ = "notification_templates"
    __table_args__ = (UniqueConstraint("organization_id", "template_key"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    template_key: Mapped[str] = mapped_column(String(64))
    subject_template: Mapped[str] = mapped_column(String(255))
    body_text_template: Mapped[str] = mapped_column(Text)
    body_html_template: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class EmailTask(UUIDPk, Timestamps, Base):
    __tablename__ = "email_tasks"
    __table_args__ = (
        Index("ix_email_tasks_status_next", "status", "next_attempt_at"),
        # a letter that must go out once (per meeting version and recipient, per reminder...)
        Index(
            "uq_email_tasks_dedup_key",
            "dedup_key",
            unique=True,
            postgresql_where=text("dedup_key IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    recipient_email: Mapped[str] = mapped_column(String(320))
    template: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[EmailStatus] = mapped_column(
        str_enum(EmailStatus, "email_status"), default=EmailStatus.pending
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    sent_at: Mapped[datetime | None]
    dedup_key: Mapped[str | None] = mapped_column(String(200))


# --------------------------------------------------------------------------- system


class AuditRecord(UUIDPk, Base):
    __tablename__ = "audit_records"
    __table_args__ = (
        Index("ix_audit_org_time", "organization_id", "occurred_at", "id"),
        Index("ix_audit_org_dept_time", "organization_id", "department_id", "occurred_at"),
        Index("ix_audit_dept_scope", "department_scope_ids", postgresql_using="gin"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    workspace_id: Mapped[uuid.UUID | None]
    department_id: Mapped[uuid.UUID | None]
    department_scope_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    actor_user_id: Mapped[uuid.UUID | None]
    actor_type: Mapped[str] = mapped_column(String(16), default="user")
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[str | None] = mapped_column(String(64))
    changes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)
    request_id: Mapped[str | None] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)


class OutboxEvent(UUIDPk, Base):
    __tablename__ = "outbox_events"
    __table_args__ = (Index("ix_outbox_status_created", "status", "created_at"),)

    event_id: Mapped[uuid.UUID] = mapped_column(unique=True, default=uuid.uuid4)
    event_type: Mapped[str] = mapped_column(String(64))
    event_version: Mapped[int] = mapped_column(Integer, default=1)
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    actor_id: Mapped[uuid.UUID | None]
    organization_id: Mapped[uuid.UUID | None]
    workspace_id: Mapped[uuid.UUID | None]
    department_id: Mapped[uuid.UUID | None]
    aggregate_type: Mapped[str] = mapped_column(String(64))
    aggregate_id: Mapped[uuid.UUID]
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[OutboxStatus] = mapped_column(
        str_enum(OutboxStatus, "outbox_status"), default=OutboxStatus.pending
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    published_at: Mapped[datetime | None]


# --------------------------------------------------------------------------- admin AI agent


class AIConversation(UUIDPk, Timestamps, Base):
    __tablename__ = "ai_conversations"
    __table_args__ = (Index("ix_ai_conversations_user_updated", "user_id", "updated_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(255))
    model: Mapped[str] = mapped_column(String(128))
    permission_mode: Mapped[AIPermissionMode] = mapped_column(
        str_enum(AIPermissionMode, "ai_permission_mode"),
        default=AIPermissionMode.default,
        server_default=AIPermissionMode.default.value,
    )


class AIRun(UUIDPk, CreatedAt, Base):
    __tablename__ = "ai_runs"
    __table_args__ = (
        Index("ix_ai_runs_status_created", "status", "created_at"),
        Index(
            "uq_ai_runs_one_active_per_conversation",
            "conversation_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'awaiting_confirmation')"),
        ),
        Index(
            "ix_ai_runs_memory_pending",
            "finished_at",
            postgresql_where=text("status = 'completed' AND memory_analyzed_at IS NULL"),
        ),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_conversations.id", ondelete="CASCADE"), index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    model: Mapped[str] = mapped_column(String(128))
    custom_provider_updated_at: Mapped[datetime | None]
    status: Mapped[AIRunStatus] = mapped_column(
        str_enum(AIRunStatus, "ai_run_status"), default=AIRunStatus.queued
    )
    pending_action: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    page_context: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    kb_space_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("kb_spaces.id", ondelete="SET NULL"))
    memory_analyzed_at: Mapped[datetime | None]
    steps: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls_count: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    queued_at: Mapped[datetime | None] = mapped_column(default=utcnow)
    started_at: Mapped[datetime | None]
    heartbeat_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    # none | partial | rolled_back
    rollback_status: Mapped[str] = mapped_column(String(16), default="none", server_default="none")
    rolled_back_at: Mapped[datetime | None]


class AIMessage(UUIDPk, CreatedAt, Base):
    __tablename__ = "ai_messages"
    __table_args__ = (Index("ix_ai_messages_conversation_created", "conversation_id", "created_at", "seq"),)

    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_conversations.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ai_runs.id", ondelete="SET NULL"))
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[AIMessageRole] = mapped_column(str_enum(AIMessageRole, "ai_message_role"))
    content: Mapped[str | None] = mapped_column(Text)
    # assistant: [{"id", "name", "arguments"}]; tool: name of the tool answered
    tool_calls: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    tool_call_id: Mapped[str | None] = mapped_column(String(128))
    tool_name: Mapped[str | None] = mapped_column(String(64))
    is_error: Mapped[bool] = mapped_column(Boolean, default=False)
    attachment_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # chat | rollback
    kind: Mapped[str] = mapped_column(String(16), default="chat", server_default="chat")


class AIAttachment(UUIDPk, CreatedAt, Base):
    __tablename__ = "ai_attachments"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_conversations.id", ondelete="CASCADE"), index=True
    )
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    file_format: Mapped[str] = mapped_column(String(16))
    kind: Mapped[AIAttachmentKind] = mapped_column(str_enum(AIAttachmentKind, "ai_attachment_kind"))
    size_bytes: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    extracted_text: Mapped[str | None] = mapped_column(Text, deferred=True)
    extraction_note: Mapped[str | None] = mapped_column(String(500))


class AIAction(UUIDPk, CreatedAt, Base):
    """A mutating API call made by the agent, with what is needed to undo it."""

    __tablename__ = "ai_actions"
    __table_args__ = (
        Index("ix_ai_actions_run_created", "run_id", "created_at"),
        Index("ix_ai_actions_conversation_created", "conversation_id", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_conversations.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_runs.id", ondelete="CASCADE"))
    tool_call_id: Mapped[str] = mapped_column(String(128))
    method: Mapped[str] = mapped_column(String(8))
    path: Mapped[str] = mapped_column(String(512))
    description: Mapped[str] = mapped_column(String(500))
    intent: Mapped[str | None] = mapped_column(String(500))
    request_query: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    request_body: Mapped[Any] = mapped_column(JSONB, nullable=True)
    response_status: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[Any] = mapped_column(JSONB, nullable=True)
    before: Mapped[Any] = mapped_column(JSONB, nullable=True)
    reversibility: Mapped[str] = mapped_column(String(16))
    compensation: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    note: Mapped[str | None] = mapped_column(String(500))
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    parent_type: Mapped[str | None] = mapped_column(String(32))
    parent_id: Mapped[str | None] = mapped_column(String(64))
    # none | rolled_back | covered | failed | not_reversible | nothing_to_do
    rollback_status: Mapped[str] = mapped_column(String(16), default="none")
    rollback_error: Mapped[str | None] = mapped_column(Text)
    rolled_back_at: Mapped[datetime | None]


# --------------------------------------------------------------------------- chat assistant (/ai/chat)


class AIChatThread(UUIDPk, Timestamps, Base):
    __tablename__ = "ai_chat_threads"
    __table_args__ = (Index("ix_ai_chat_threads_user_updated", "user_id", "updated_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(255))
    lesson_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lessons.id", ondelete="SET NULL"))
    # a document chat (scenario kb_edit) is bound to its knowledge-base document
    kb_document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True
    )
    # scenario state, e.g. the three-question trainer: {"scenario": "quiz_me", "lesson_id", "questions", ...}
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class AIChatMessage(UUIDPk, CreatedAt, Base):
    __tablename__ = "ai_chat_messages"
    __table_args__ = (
        Index("ix_ai_chat_messages_thread_seq", "thread_id", "seq"),
        Index(
            "uq_ai_chat_messages_client_message",
            "user_id",
            "client_message_id",
            unique=True,
            postgresql_where=text("client_message_id IS NOT NULL"),
        ),
    )

    thread_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_chat_threads.id", ondelete="CASCADE"))
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    action_type: Mapped[str] = mapped_column(String(32))
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_from_knowledge_base: Mapped[bool] = mapped_column(Boolean, default=False)
    sources: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    # set on the user message when the client sends one: a repeated request returns the stored answer
    client_message_id: Mapped[str | None] = mapped_column(String(64))
    # assistant only: suggestion (editor), quiz progress, model, tokens, latency
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)


# --------------------------------------------------------------------------- knowledge index (RAG)


class LessonDocument(UUIDPk, CreatedAt, Base):
    """A PDF/DOCX/... attached to a lesson as extra material; its text is indexed with the lesson."""

    __tablename__ = "lesson_documents"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    file_format: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    extracted_text: Mapped[str | None] = mapped_column(Text, deferred=True)
    extraction_note: Mapped[str | None] = mapped_column(String(500))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBChunk(UUIDPk, CreatedAt, Base):
    """A searchable piece of a lesson version, of a lesson document or of a knowledge-base document.
    Never contains answer keys."""

    __tablename__ = "kb_chunks"
    __table_args__ = (
        Index("ix_kb_chunks_org_lesson", "organization_id", "lesson_id"),
        Index("ix_kb_chunks_version", "lesson_version_id"),
        Index("ix_kb_chunks_document", "document_id"),
        Index("ix_kb_chunks_kb_document", "kb_document_id"),
        Index("ix_kb_chunks_org_space", "organization_id", "kb_space_id"),
        Index("ix_kb_chunks_tsv", "tsv", postgresql_using="gin"),
        CheckConstraint("(lesson_id IS NULL) <> (kb_document_id IS NULL)", name="one_source"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    lesson_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"))
    kb_document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE")
    )
    kb_space_id: Mapped[uuid.UUID | None] = mapped_column()
    # ids of the top-level blocks of a knowledge-base document this chunk was built from
    block_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    # exactly one of the two: a chunk of a lesson version or of a lesson document
    lesson_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lesson_versions.id", ondelete="CASCADE")
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lesson_documents.id", ondelete="CASCADE")
    )
    lesson_version_number: Mapped[int | None] = mapped_column(Integer)
    lesson_title: Mapped[str] = mapped_column(String(255))
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list)
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int] = mapped_column(Integer)
    source_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[Any] = mapped_column(Vector(), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(128))
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR, Computed("to_tsvector('russian', lesson_title || ' ' || content)", persisted=True)
    )


class KBIndexJob(UUIDPk, CreatedAt, Base):
    """Asynchronous (re)indexing of one lesson. Duplicate pending jobs are collapsed by the worker."""

    __tablename__ = "kb_index_jobs"
    __table_args__ = (
        Index("ix_kb_index_jobs_status_created", "status", "created_at"),
        Index("ix_kb_index_jobs_lesson_status", "lesson_id", "status"),
        Index("ix_kb_index_jobs_kb_document_status", "kb_document_id", "status"),
        CheckConstraint("(lesson_id IS NULL) <> (kb_document_id IS NULL)", name="one_source"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    # no FK: the job must outlive a deleted source to be a no-op, and the source may not be flushed yet;
    # exactly one of the two is set
    lesson_id: Mapped[uuid.UUID | None] = mapped_column()
    kb_document_id: Mapped[uuid.UUID | None] = mapped_column()
    reason: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|processing|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class AIEscalation(UUIDPk, CreatedAt, Base):
    """ "Ask the methodologist": a question the assistant could not settle, forwarded to a human."""

    __tablename__ = "ai_escalations"
    __table_args__ = (Index("ix_ai_escalations_org_created", "organization_id", "created_at"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_chat_threads.id", ondelete="CASCADE"))
    # one escalation per assistant message: repeated clicks do not create duplicates
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_chat_messages.id", ondelete="CASCADE"), unique=True
    )
    lesson_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("lessons.id", ondelete="SET NULL"))
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    comment: Mapped[str | None] = mapped_column(Text)
    route: Mapped[str] = mapped_column(String(16))  # lesson_author | admins
    recipient_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    email_task_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)


class AIProviderSettings(UUIDPk, Timestamps, Base):
    """Custom OpenAI-compatible endpoint of a company (BYOK). The API key is stored encrypted."""

    __tablename__ = "ai_provider_settings"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), unique=True
    )
    base_url: Mapped[str | None] = mapped_column(String(500))
    model_name: Mapped[str | None] = mapped_column(String(128))
    api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    api_key_hint: Mapped[str | None] = mapped_column(String(16))
    is_custom_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_agent_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    models: Mapped[list[Any] | None] = mapped_column(JSONB)
    verified_at: Mapped[datetime | None]
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class AIUsageDaily(UUIDPk, Timestamps, Base):
    """Requests to the standard AI provider per quota day. subject_id is the employee or, for
    company-wide tariffs, the organization itself."""

    __tablename__ = "ai_usage_daily"
    __table_args__ = (UniqueConstraint("organization_id", "subject_id", "day"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    subject_id: Mapped[uuid.UUID] = mapped_column()
    day: Mapped[date] = mapped_column(Date)
    requests: Mapped[int] = mapped_column(Integer, default=0)


class AIPiiMap(UUIDPk, Timestamps, Base):
    """Encrypted label <-> value map of one AI dialog: the provider sees labels, users see values.

    A cache of consistent numbering, not the source of truth (messages keep real values): a lost, expired
    or undecryptable map only starts a new numbering.
    """

    __tablename__ = "ai_pii_maps"
    __table_args__ = (UniqueConstraint("scope_type", "scope_id"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scope_type: Mapped[AIPiiScopeType] = mapped_column(str_enum(AIPiiScopeType, "ai_pii_scope_type"))
    scope_id: Mapped[uuid.UUID]
    mapping_enc: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime] = mapped_column(index=True)


class AIChatLog(UUIDPk, CreatedAt, Base):
    """One answered assistant request: texts, origin, provider, tokens, latency and the user's rating."""

    __tablename__ = "ai_chat_logs"
    __table_args__ = (
        Index("ix_ai_chat_logs_org_created", "organization_id", "created_at"),
        CheckConstraint("rating IN (1, -1)", name="rating_value"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_chat_threads.id", ondelete="CASCADE"))
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_chat_messages.id", ondelete="CASCADE"), unique=True
    )
    action_type: Mapped[str] = mapped_column(String(32))
    origin: Mapped[str] = mapped_column(String(32))
    prompt: Mapped[str] = mapped_column(Text)
    response: Mapped[str] = mapped_column(Text)
    is_from_kb: Mapped[bool] = mapped_column(Boolean, default=False)
    sources_json: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    provider_type: Mapped[str] = mapped_column(String(16))  # default | custom
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    rating: Mapped[int | None] = mapped_column(Integer)  # 1 | -1 | NULL


# --------------------------------------------------------------------------- corporate calendar


class CalendarEvent(UUIDPk, Timestamps, Base):
    """One entry of a user's calendar. Four kinds share the table:

    - internal_meeting: a meeting inside the company; `owner_id` is the organizer, the invited
      colleagues live in `calendar_event_attendees`;
    - study_slot: time an employee has blocked for an assigned lesson;
    - lesson_deadline: the due date of an assignment, maintained by the system, always all-day;
    - external_google: a private copy of an event from the owner's Google calendar.

    Time. `start_at`/`end_at` are instants (stored in UTC), `timezone` is the IANA zone the event was
    planned in. An all-day event additionally keeps its local dates (`end_date` is exclusive): the
    dates are what is shown, so a deadline never moves to a neighbouring day because of UTC.
    For all-day rows `start_at`/`end_at` are the local midnights of those dates in `timezone`.
    """

    __tablename__ = "calendar_events"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="end_after_start"),
        CheckConstraint(
            "(all_day AND start_date IS NOT NULL AND end_date IS NOT NULL AND end_date > start_date)"
            " OR (NOT all_day AND start_date IS NULL AND end_date IS NULL)",
            name="all_day_dates",
        ),
        # external_* describe the Google original and exist only for imported events
        CheckConstraint(
            "(type = 'external_google') = (external_event_id IS NOT NULL)", name="external_mapping"
        ),
        CheckConstraint(
            "(external_event_id IS NULL) = (external_calendar_id IS NULL)", name="external_calendar"
        ),
        CheckConstraint(
            "type NOT IN ('study_slot', 'lesson_deadline') OR assignment_id IS NOT NULL",
            name="lesson_types_have_assignment",
        ),
        CheckConstraint("type <> 'lesson_deadline' OR all_day", name="deadline_is_all_day"),
        Index("ix_calendar_events_owner_range", "organization_id", "owner_id", "start_at", "end_at"),
        # "everything that has not ended before X": keeps range reads independent of the amount of history
        Index("ix_calendar_events_owner_end", "owner_id", "end_at"),
        Index(
            "uq_calendar_events_external",
            "owner_id",
            "external_calendar_id",
            "external_event_id",
            unique=True,
            postgresql_where=text("external_event_id IS NOT NULL"),
        ),
        # a repeated "create" with the same key from the same user returns the first event
        Index(
            "uq_calendar_events_owner_idempotency_key",
            "owner_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_calendar_events_deadline_assignment",
            "assignment_id",
            unique=True,
            postgresql_where=text("type = 'lesson_deadline'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[CalendarEventType] = mapped_column(str_enum(CalendarEventType, "calendar_event_type"))
    status: Mapped[CalendarEventStatus] = mapped_column(
        str_enum(CalendarEventStatus, "calendar_event_status"), default=CalendarEventStatus.confirmed
    )
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    timezone: Mapped[str] = mapped_column(String(64))
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    # does the event occupy the owner's time for colleagues (Free/Busy); deadlines and "free" events do not
    is_busy: Mapped[bool] = mapped_column(Boolean, default=True)
    lesson_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lessons.id", ondelete="SET NULL"), index=True
    )
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), index=True
    )
    meeting_url: Mapped[str | None] = mapped_column(String(2000))
    # Google original of an imported event: calendar, event id and the version markers used by sync
    external_calendar_id: Mapped[str | None] = mapped_column(String(255))
    external_event_id: Mapped[str | None] = mapped_column(String(1024))
    external_etag: Mapped[str | None] = mapped_column(String(255))
    external_updated_at: Mapped[datetime | None]
    external_ical_uid: Mapped[str | None] = mapped_column(String(1024))
    # grows with every change of a platform event: optimistic locking and the ICS SEQUENCE
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    # Google Meet of an internal meeting: pending | ready | failed | removed (see calendar/meet.py)
    conference_state: Mapped[str | None] = mapped_column(String(16))
    # the createRequest id: stays the same for one request, so a repeated write gets the same conference
    conference_request_id: Mapped[str | None] = mapped_column(String(64))


class MeetingTranscript(UUIDPk, CreatedAt, Base):
    __tablename__ = "meeting_transcripts"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')", name="valid_status"),
        Index(
            "ix_meeting_transcripts_pending",
            "created_at",
            postgresql_where=text("status IN ('queued', 'processing')"),
        ),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("calendar_events.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[str] = mapped_column(String(16))
    lease_token: Mapped[uuid.UUID | None]
    lease_until: Mapped[datetime | None]
    transcript: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(64))


class ProjectRecording(UUIDPk, CreatedAt, Base):
    __tablename__ = "project_recordings"
    __table_args__ = (
        UniqueConstraint("space_id", "user_id"),
        CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')", name="valid_status"),
        Index(
            "ix_project_recordings_pending",
            "created_at",
            postgresql_where=text("status IN ('queued', 'processing')"),
        ),
    )

    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_spaces.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16))
    lease_token: Mapped[uuid.UUID | None]
    lease_until: Mapped[datetime | None]
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("kb_documents.id", ondelete="SET NULL"))
    error_code: Mapped[str | None] = mapped_column(String(64))


class CalendarEventAttendee(UUIDPk, Timestamps, Base):
    """A colleague invited to an internal meeting and their answer. The organizer is not listed here."""

    __tablename__ = "calendar_event_attendees"
    __table_args__ = (
        UniqueConstraint("event_id", "user_id"),
        Index("ix_calendar_event_attendees_user_event", "user_id", "event_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("calendar_events.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    rsvp_status: Mapped[RsvpStatus] = mapped_column(
        str_enum(RsvpStatus, "calendar_rsvp_status"), default=RsvpStatus.needs_action
    )
    responded_at: Mapped[datetime | None]


class CalendarGoogleAccount(UUIDPk, Timestamps, Base):
    """A user's Google account connected to their calendar. Tokens are stored encrypted (AES-256-GCM,
    GOOGLE_TOKENS_KEY) and never leave the server."""

    __tablename__ = "calendar_google_accounts"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    # "sub" of the Google account: one Google account belongs to one platform user at a time
    google_subject: Mapped[str] = mapped_column(String(255), unique=True)
    google_email: Mapped[str | None] = mapped_column(String(320))
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[GoogleAccountStatus] = mapped_column(
        str_enum(GoogleAccountStatus, "google_account_status"), default=GoogleAccountStatus.active
    )
    access_token_encrypted: Mapped[str | None] = mapped_column(Text)
    access_token_expires_at: Mapped[datetime | None]
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    connected_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    last_refreshed_at: Mapped[datetime | None]
    # machine code of the last failure (invalid_grant, scope_missing...), never Google's text
    last_error: Mapped[str | None] = mapped_column(String(64))
    last_synced_at: Mapped[datetime | None]
    # import of the Google calendar: pending | running | idle | error
    sync_state: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    sync_error: Mapped[str | None] = mapped_column(String(64))
    # Google's cursor for incremental changes, saved only after a complete import
    sync_token: Mapped[str | None] = mapped_column(Text)
    # the period the local copy covers; outside it Google events are unknown
    sync_window_start: Mapped[datetime | None]
    sync_window_end: Mapped[datetime | None]
    calendar_timezone: Mapped[str | None] = mapped_column(String(64))


class CalendarOAuthState(UUIDPk, CreatedAt, Base):
    """One started "connect Google" attempt: single use, short-lived, bound to the user who started it."""

    __tablename__ = "calendar_oauth_states"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    code_verifier_encrypted: Mapped[str] = mapped_column(Text)
    redirect_uri: Mapped[str] = mapped_column(String(2000))
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class CalendarGoogleSyncJob(UUIDPk, Timestamps, Base):
    """A queued sync of one connected Google calendar.

    Per account at most one job runs and at most one waits: requests that arrive while one is waiting
    are folded into it, and a waiting job starts only after the running one has finished.
    """

    __tablename__ = "calendar_google_sync_jobs"
    __table_args__ = (
        Index(
            "uq_calendar_google_sync_jobs_queued",
            "account_id",
            unique=True,
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "uq_calendar_google_sync_jobs_running",
            "account_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        Index("ix_calendar_google_sync_jobs_status_available", "status", "available_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("calendar_google_accounts.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16), default="full")  # full | incremental
    # connected | reconnected | migration | schedule | view | manual | push
    reason: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(String(64))
    imported: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    pages: Mapped[int] = mapped_column(Integer, default=0)


class CalendarGoogleExport(UUIDPk, Timestamps, Base):
    """A participant's copy of a platform event in their Google calendar: what should be there and
    what was last written. Rows whose two halves differ are the worker's to-do list."""

    __tablename__ = "calendar_google_exports"
    __table_args__ = (
        UniqueConstraint("account_id", "google_event_id"),
        Index("ix_calendar_google_exports_available", "available_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    # disconnecting Google drops the bookkeeping; copies already in Google stay there
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("calendar_google_accounts.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # SET NULL: a deleted event (a revoked lesson takes its slots) still has a copy to remove from Google
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("calendar_events.id", ondelete="SET NULL"), index=True
    )
    google_event_id: Mapped[str] = mapped_column(String(64))
    wanted: Mapped[bool] = mapped_column(Boolean, default=True)
    wanted_version: Mapped[int] = mapped_column(Integer, default=1)
    exported: Mapped[bool] = mapped_column(Boolean, default=False)
    exported_version: Mapped[int | None] = mapped_column(Integer)
    exported_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(String(64))


# --------------------------------------------------------------------------- knowledge base


class KBSpace(UUIDPk, Timestamps, Base):
    """A knowledge base: company-wide or of a project/team. Holds a tree of documents."""

    __tablename__ = "kb_spaces"
    __table_args__ = (
        CheckConstraint("(kind = 'personal') = (owner_user_id IS NOT NULL)", name="personal_owner"),
        Index(
            "uq_kb_spaces_personal_owner",
            "organization_id",
            "owner_user_id",
            unique=True,
            postgresql_where=text("kind = 'personal'"),
        ),
        Index(
            "uq_kb_spaces_organization_system",
            "organization_id",
            unique=True,
            postgresql_where=text("kind = 'organization'"),
        ),
    )

    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), unique=True
    )

    department_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), unique=True
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[KBSpaceKind] = mapped_column(
        str_enum(KBSpaceKind, "kb_space_kind"), default=KBSpaceKind.shared, server_default="shared"
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    archived_at: Mapped[datetime | None]


class KBDocument(UUIDPk, Timestamps, Base):
    """A page (editable block document) or a file (PDF shown as is). Pages nest like in Notion:
    adjacency list (source of truth) + materialized path `/{root}/.../{self}/`."""

    __tablename__ = "kb_documents"
    __table_args__ = (
        Index("ix_kb_documents_space_parent", "space_id", "parent_id", "position"),
        Index(
            "ix_kb_documents_org_path", "organization_id", "path", postgresql_ops={"path": "text_pattern_ops"}
        ),
        Index(
            "uq_kb_documents_agent_rules",
            "space_id",
            unique=True,
            postgresql_where=text("kind = 'agent_rules' AND archived_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_spaces.id", ondelete="CASCADE"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True
    )
    path: Mapped[str] = mapped_column(Text)
    depth: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[KBDocumentKind] = mapped_column(str_enum(KBDocumentKind, "kb_document_kind"))
    title: Mapped[str] = mapped_column(String(255))
    summary: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    content_updated_at: Mapped[datetime | None]
    archived_at: Mapped[datetime | None]
    archived_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    cover_file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_files.id", ondelete="SET NULL", use_alter=True)
    )


class KBDocumentContent(Base):
    """Content of a page. `ydoc_state` is the live collaborative state (Yjs), `content_json` the
    ProseMirror JSON derived from it on every store; a page without Yjs state is seeded from the JSON."""

    __tablename__ = "kb_document_contents"

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), primary_key=True
    )
    ydoc_state: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    content_json: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict)
    plain_text: Mapped[str] = mapped_column(Text, default="", deferred=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBDocumentVersion(UUIDPk, CreatedAt, Base):
    """Immutable snapshot of a page."""

    __tablename__ = "kb_document_versions"
    __table_args__ = (UniqueConstraint("document_id", "number"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255))
    content_json: Mapped[dict[str, object]] = mapped_column(JSONB, deferred=True)
    revision: Mapped[int] = mapped_column(Integer)
    reason: Mapped[KBVersionReason] = mapped_column(str_enum(KBVersionReason, "kb_version_reason"))
    author_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_change_proposals.id", ondelete="SET NULL", use_alter=True)
    )


class KBFile(UUIDPk, CreatedAt, Base):
    """A stored file of a document: its original upload (`source`) or an image/attachment in it (`inline`)."""

    __tablename__ = "kb_files"

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[KBFileRole] = mapped_column(str_enum(KBFileRole, "kb_file_role"))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    file_format: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    checksum: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    extracted_text: Mapped[str | None] = mapped_column(Text, deferred=True)
    extraction_note: Mapped[str | None] = mapped_column(String(500))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBLink(UUIDPk, CreatedAt, Base):
    """A link between documents. `manual`: a symmetric relation ("related materials"), one row per pair;
    `content`: derived from mentions/link blocks of the source page, rebuilt on every content store."""

    __tablename__ = "kb_links"
    __table_args__ = (
        Index(
            "uq_kb_links_manual_pair",
            func.least(text("source_document_id"), text("target_document_id")),
            func.greatest(text("source_document_id"), text("target_document_id")),
            unique=True,
            postgresql_where=text("origin = 'manual'"),
        ),
        Index("ix_kb_links_source", "source_document_id", "origin"),
        Index("ix_kb_links_target", "target_document_id", "origin"),
        CheckConstraint("source_document_id <> target_document_id", name="not_self"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    source_document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    target_document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    source_block_id: Mapped[str | None] = mapped_column(String(64))
    target_block_id: Mapped[str | None] = mapped_column(String(64))
    origin: Mapped[KBLinkOrigin] = mapped_column(str_enum(KBLinkOrigin, "kb_link_origin"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBAccessRule(UUIDPk, CreatedAt, Base):
    """Who may do what in a space (document_id NULL) or in a document subtree. Rules only add rights."""

    __tablename__ = "kb_access_rules"
    __table_args__ = (
        UniqueConstraint(
            "space_id",
            "document_id",
            "subject_type",
            "subject_id",
            "subject_role",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_kb_access_rules_org", "organization_id"),
        CheckConstraint(
            "(subject_type = 'all' AND subject_id IS NULL AND subject_role IS NULL)"
            " OR (subject_type IN ('department', 'user') AND subject_id IS NOT NULL AND subject_role IS NULL)"
            " OR (subject_type = 'role' AND subject_id IS NULL AND subject_role IS NOT NULL)",
            name="subject",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_spaces.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    subject_type: Mapped[KBSubjectType] = mapped_column(str_enum(KBSubjectType, "kb_subject_type"))
    subject_id: Mapped[uuid.UUID | None] = mapped_column()
    subject_role: Mapped[str | None] = mapped_column(String(32))
    level: Mapped[KBAccessLevel] = mapped_column(str_enum(KBAccessLevel, "kb_access_level"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBResponsible(UUIDPk, CreatedAt, Base):
    """A person accountable for a space (document_id NULL) or a document subtree: approves changes there
    and receives proposals."""

    __tablename__ = "kb_responsibles"
    __table_args__ = (
        UniqueConstraint("space_id", "document_id", "user_id", postgresql_nulls_not_distinct=True),
        Index("ix_kb_responsibles_org_user", "organization_id", "user_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_spaces.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class KBChangeProposal(UUIDPk, Timestamps, Base):
    """Proposed block-level changes of a page (by the AI or a person). Nothing changes until a user with
    the `approve` level applies it. operations: [{id, op, block_id, before, after, status}]."""

    __tablename__ = "kb_change_proposals"
    __table_args__ = (Index("ix_kb_change_proposals_document_status", "document_id", "status"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_spaces.id", ondelete="CASCADE"))
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"))
    author_type: Mapped[str] = mapped_column(String(8))  # ai | user
    source: Mapped[str] = mapped_column(String(16))  # ai_chat | ai_agent | user | meeting
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    chat_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ai_chat_messages.id", ondelete="SET NULL")
    )
    summary: Mapped[str] = mapped_column(Text)
    base_revision: Mapped[int] = mapped_column(Integer)
    operations: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list)
    status: Mapped[KBProposalStatus] = mapped_column(
        str_enum(KBProposalStatus, "kb_proposal_status"), default=KBProposalStatus.pending
    )
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None]
    applied_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_document_versions.id", ondelete="SET NULL")
    )


from app.domains.access.models import CustomRole, CustomRoleBinding  # noqa: E402, F401
