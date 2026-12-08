"""Declarative base, shared column mixins and enums."""

import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        list[str]: JSONB,
    }


def utcnow() -> datetime:
    return datetime.now(UTC)


class UUIDPk:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class CreatedAt:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow)


class Timestamps(CreatedAt):
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), default=utcnow, onupdate=utcnow)


def str_enum(enum_cls: type[enum.StrEnum], name: str) -> Any:
    """Store StrEnum values as VARCHAR + CHECK (easier to evolve than native PG enums)."""
    from sqlalchemy import Enum

    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class OrganizationStatus(enum.StrEnum):
    active = "active"
    suspended = "suspended"


class WorkspaceKind(enum.StrEnum):
    organization = "organization"
    cross_organization = "cross_organization"


class WorkspaceStatus(enum.StrEnum):
    active = "active"
    archived = "archived"


class InvitationStatus(enum.StrEnum):
    pending = "pending"
    accepted = "accepted"
    expired = "expired"
    revoked = "revoked"


class SubscriptionStatus(enum.StrEnum):
    active = "active"
    past_due = "past_due"
    cancelled = "cancelled"


class UserStatus(enum.StrEnum):
    pending = "pending"
    active = "active"
    blocked = "blocked"


class DepartmentStatus(enum.StrEnum):
    active = "active"
    archived = "archived"


class ImportStatus(enum.StrEnum):
    pending = "pending"
    processing = "processing"
    completed = "completed"
    completed_with_errors = "completed_with_errors"
    failed = "failed"


class LessonStatus(enum.StrEnum):
    draft = "draft"
    published = "published"
    archived = "archived"


class BlockType(enum.StrEnum):
    text = "text"
    image = "image"
    video_link = "video_link"
    video_file = "video_file"
    question_single = "question_single"
    question_multiple = "question_multiple"
    question_matching = "question_matching"
    definition_card = "definition_card"


QUESTION_TYPES = frozenset(
    {BlockType.question_single, BlockType.question_multiple, BlockType.question_matching}
)


class AssignmentStatus(enum.StrEnum):
    assigned = "assigned"
    in_progress = "in_progress"
    completed = "completed"
    expired = "expired"
    revoked = "revoked"


class AttemptStatus(enum.StrEnum):
    in_progress = "in_progress"
    completed = "completed"
    abandoned = "abandoned"


class EmailStatus(enum.StrEnum):
    pending = "pending"
    sent = "sent"
    failed = "failed"
    suppressed = "suppressed"


class OutboxStatus(enum.StrEnum):
    pending = "pending"
    published = "published"
    failed = "failed"


class AIRunStatus(enum.StrEnum):
    queued = "queued"
    running = "running"
    awaiting_confirmation = "awaiting_confirmation"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


AI_ACTIVE_RUN_STATUSES = frozenset(
    {AIRunStatus.queued, AIRunStatus.running, AIRunStatus.awaiting_confirmation}
)


class AIPermissionMode(enum.StrEnum):
    default = "default"
    accept_edits = "accept_edits"
    plan = "plan"
    auto = "auto"


class AIMessageRole(enum.StrEnum):
    user = "user"
    assistant = "assistant"
    tool = "tool"


class AIAttachmentKind(enum.StrEnum):
    image = "image"
    document = "document"


class AIPiiScopeType(enum.StrEnum):
    agent_conversation = "agent_conversation"
    assistant_thread = "assistant_thread"
    memory_analysis = "memory_analysis"


class CalendarEventType(enum.StrEnum):
    internal_meeting = "internal_meeting"
    study_slot = "study_slot"
    lesson_deadline = "lesson_deadline"
    external_google = "external_google"


class CalendarEventStatus(enum.StrEnum):
    confirmed = "confirmed"
    cancelled = "cancelled"


class GoogleAccountStatus(enum.StrEnum):
    active = "active"
    # Google no longer accepts the refresh token (revoked, expired, password reset): connect again
    reconnect_required = "reconnect_required"


class RsvpStatus(enum.StrEnum):
    needs_action = "needs_action"
    accepted = "accepted"
    declined = "declined"
    tentative = "tentative"


class KBDocumentKind(enum.StrEnum):
    page = "page"
    file = "file"
    agent_rules = "agent_rules"
    agent_skill = "agent_skill"


CONTENT_DOCUMENT_KINDS = (KBDocumentKind.page, KBDocumentKind.file)
AGENT_DOCUMENT_KINDS = (KBDocumentKind.agent_rules, KBDocumentKind.agent_skill)
EDITABLE_DOCUMENT_KINDS = (KBDocumentKind.page, *AGENT_DOCUMENT_KINDS)


class KBSpaceKind(enum.StrEnum):
    shared = "shared"
    personal = "personal"
    organization = "organization"


class KBAccessLevel(enum.StrEnum):
    view = "view"
    edit = "edit"
    approve = "approve"
    manage = "manage"


class KBSubjectType(enum.StrEnum):
    all = "all"
    department = "department"
    user = "user"
    role = "role"


class KBFileRole(enum.StrEnum):
    source = "source"
    inline = "inline"


class KBVersionReason(enum.StrEnum):
    autosave = "autosave"
    checkpoint = "checkpoint"
    import_ = "import"
    proposal = "proposal"
    restore = "restore"
    convert = "convert"
    ai_memory = "ai_memory"


class KBLinkOrigin(enum.StrEnum):
    manual = "manual"
    content = "content"


class KBProposalStatus(enum.StrEnum):
    pending = "pending"
    applied = "applied"
    partially_applied = "partially_applied"
    rejected = "rejected"
