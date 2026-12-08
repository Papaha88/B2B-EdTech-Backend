"""Wire contracts of the knowledge-base API."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

import msgspec

from app.core.schemas import NonEmptyStr255, OptText5000, Schema
from app.db.base import KBAccessLevel, KBSubjectType
from app.domains.knowledge_base.access import LevelCode

Title = Annotated[str, msgspec.Meta(max_length=255)]


class SpaceCreate(Schema, kw_only=True):
    name: NonEmptyStr255
    description: OptText5000 = None
    visibility: Literal["organization", "restricted"] = "organization"


class SpaceUpdate(Schema, kw_only=True):
    name: NonEmptyStr255 | None = None
    description: OptText5000 = None


class SpaceResponse(Schema, kw_only=True):
    id: uuid.UUID
    kind: Literal["shared", "personal", "organization"]
    name: str
    description: str | None
    level: LevelCode | None
    capabilities: list[str]
    documents: int
    created_at: datetime
    project_id: uuid.UUID | None = None


class RuleIn(Schema, kw_only=True):
    subject_type: KBSubjectType
    subject_id: uuid.UUID | None = None
    subject_role: Annotated[str, msgspec.Meta(max_length=32)] | None = None
    level: KBAccessLevel


class RulesReplace(Schema, kw_only=True):
    rules: Annotated[list[RuleIn], msgspec.Meta(max_length=200)]


class RuleResponse(Schema, kw_only=True):
    id: uuid.UUID
    subject_type: KBSubjectType
    subject_id: uuid.UUID | None
    subject_role: str | None
    subject_name: str | None
    level: KBAccessLevel


class ResponsiblesReplace(Schema, kw_only=True):
    user_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=50)]


class UserBrief(Schema, kw_only=True):
    id: uuid.UUID
    name: str
    email: str


class DocumentCreate(Schema, kw_only=True):
    title: Title = ""
    parent_id: uuid.UUID | None = None
    related_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=50)] = []
    markdown: Annotated[str, msgspec.Meta(max_length=200_000)] | None = None


Summary = Annotated[str, msgspec.Meta(max_length=1000)]


class DocumentUpdate(Schema, kw_only=True):
    title: Title | None = None
    summary: Summary | None = None


class DocumentTransfer(Schema, kw_only=True):
    space_id: uuid.UUID
    parent_id: uuid.UUID | None = None


class PersonalSpaceExport(Schema, kw_only=True):
    user_id: uuid.UUID
    reason: Annotated[str, msgspec.Meta(min_length=3, max_length=1000)]


class DocumentMove(Schema, kw_only=True):
    parent_id: uuid.UUID | None = None
    position: Annotated[int, msgspec.Meta(ge=0)] | None = None


class TreeItemResponse(Schema, kw_only=True):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    title: str
    kind: str
    position: int
    level: LevelCode | None
    capabilities: list[str]


class FileResponse(Schema, kw_only=True):
    id: uuid.UUID
    filename: str
    mime_type: str
    file_format: str
    size_bytes: int
    url: str
    extraction_note: str | None


class Crumb(Schema, kw_only=True):
    id: uuid.UUID
    title: str


class DocumentResponse(Schema, kw_only=True):
    id: uuid.UUID
    space_id: uuid.UUID
    space_name: str
    parent_id: uuid.UUID | None
    kind: str
    title: str
    summary: str | None
    level: LevelCode | None
    capabilities: list[str]
    content: dict[str, object] | None
    revision: int | None
    source_file: FileResponse | None
    cover_url: str | None
    breadcrumbs: list[Crumb]
    responsibles: list[UserBrief]
    pending_proposals: int
    created_at: datetime
    updated_at: datetime
    content_updated_at: datetime | None


class ImportResponse(Schema, kw_only=True):
    document: DocumentResponse
    note: str | None


class ConvertResponse(Schema, kw_only=True):
    document: DocumentResponse
    note: str | None


class RelationCreate(Schema, kw_only=True):
    document_id: uuid.UUID


class LinkResponse(Schema, kw_only=True):
    document_id: uuid.UUID
    title: str
    kind: str
    space_id: uuid.UUID
    space_name: str
    origin: str
    direction: Literal["related", "outgoing", "incoming"]
    source_block_id: str | None
    target_block_id: str | None


class LookupItem(Schema, kw_only=True):
    id: uuid.UUID
    title: str | None
    kind: str | None
    space_id: uuid.UUID | None
    accessible: bool
    archived: bool


class FoundDocument(Schema, kw_only=True):
    id: uuid.UUID
    title: str
    kind: str
    space_id: uuid.UUID
    space_name: str


class VersionResponse(Schema, kw_only=True):
    id: uuid.UUID
    number: int
    title: str
    reason: str
    revision: int
    author_ids: list[str]
    created_by: uuid.UUID | None
    proposal_id: uuid.UUID | None
    created_at: datetime


class VersionDetail(VersionResponse, kw_only=True):
    content: dict[str, object]


class ProposalResponse(Schema, kw_only=True):
    id: uuid.UUID
    document_id: uuid.UUID
    summary: str
    status: str
    author_type: str
    source: str
    requested_by: uuid.UUID | None
    base_revision: int
    operations: list[dict[str, object]]
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    applied_version_id: uuid.UUID | None
    created_at: datetime
    can_apply: bool


class ProposalOperationIn(Schema, kw_only=True):
    op: Literal["replace", "insert_after", "insert_before", "delete"]
    block_id: Annotated[str, msgspec.Meta(min_length=1, max_length=64)]
    markdown: Annotated[str, msgspec.Meta(max_length=50_000)] = ""


class ProposalCreate(Schema, kw_only=True):
    summary: Annotated[str, msgspec.Meta(max_length=500)] = ""
    operations: Annotated[list[ProposalOperationIn], msgspec.Meta(min_length=1, max_length=50)]
    apply: bool = False


class PageMarkdownResponse(Schema, kw_only=True):
    id: uuid.UUID
    title: str
    revision: int
    markdown: str


class ProposalApply(Schema, kw_only=True):
    operation_ids: Annotated[list[str], msgspec.Meta(max_length=100)] | None = None


class CollabUser(Schema, kw_only=True):
    id: uuid.UUID
    name: str


class CollabAccess(Schema, kw_only=True):
    document_id: uuid.UUID
    level: LevelCode
    read_only: bool
    user: CollabUser


class CollabState(Schema, kw_only=True):
    kind: str
    content: dict[str, object]
    ydoc_state: str | None


class CollabStore(Schema, kw_only=True):
    ydoc_state: str
    content: dict[str, object]
    editor_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=100)] = []
    checkpoint: bool = False


class CollabStored(Schema, kw_only=True):
    revision: int
    version_number: int | None


class SearchHitResponse(Schema, kw_only=True):
    document_id: uuid.UUID
    title: str
    space_id: uuid.UUID
    space_name: str
    snippet: str
    block_id: str | None
    score: float


class GraphNodeResponse(Schema, kw_only=True):
    id: uuid.UUID
    title: str
    kind: str
    space_id: uuid.UUID
    space_name: str
    degree: int


class GraphEdgeResponse(Schema, kw_only=True):
    source: uuid.UUID
    target: uuid.UUID
    origin: Literal["manual", "content"]
    count: int


class GraphResponse(Schema, kw_only=True):
    nodes: list[GraphNodeResponse]
    edges: list[GraphEdgeResponse]
    truncated: bool


class AgentDocumentResponse(Schema, kw_only=True):
    id: uuid.UUID
    kind: Literal["agent_rules", "agent_skill"]
    title: str
    summary: str | None
    updated_at: datetime
    updated_by_ai: bool
    capabilities: list[str]


class AgentOverviewResponse(Schema, kw_only=True):
    rules: AgentDocumentResponse | None
    skills: list[AgentDocumentResponse]


class SkillCreate(Schema, kw_only=True):
    title: NonEmptyStr255
    summary: Summary = ""
    markdown: Annotated[str, msgspec.Meta(max_length=100_000)] | None = None


class SkillContentResponse(Schema, kw_only=True):
    id: uuid.UUID
    space_id: uuid.UUID
    title: str
    summary: str | None
    markdown: str


class MemoryProposalCreate(Schema, kw_only=True):
    target_id: uuid.UUID | None = None
    title: Title | None = None
    summary: Summary | None = None
    markdown: Annotated[str, msgspec.Meta(min_length=1, max_length=100_000)]
    reason: Annotated[str, msgspec.Meta(max_length=500)] = ""
