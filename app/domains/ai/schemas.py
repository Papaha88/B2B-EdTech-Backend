"""Wire contracts of the AI agent API and the live event stream."""

import json
import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec

from app.core.schemas import Schema
from app.db.base import AIAttachmentKind, AIMessageRole, AIPermissionMode, AIRunStatus
from app.db.models import AIAction, AIAttachment, AIMessage, AIRun


class ModelResponse(Schema):
    id: str
    name: str
    supports_images: bool
    supports_documents: bool
    supports_tools: bool
    document_mode: str
    streaming: bool
    is_default: bool


class AttachmentCapabilities(Schema):
    image_extensions: list[str]
    document_extensions: list[str]
    max_files: int
    max_file_size_bytes: int
    max_total_size_bytes: int


class ModelsResponse(Schema):
    default_model: str
    default_permission_mode: AIPermissionMode
    models: list[ModelResponse]
    attachments: AttachmentCapabilities


class ConversationCreate(Schema):
    title: Annotated[str, msgspec.Meta(max_length=255)] | None = None
    model: Annotated[str, msgspec.Meta(max_length=128)] | None = None
    permission_mode: AIPermissionMode | None = None


class ConversationUpdate(Schema):
    title: Annotated[str, msgspec.Meta(min_length=1, max_length=255)] | None = None
    model: Annotated[str, msgspec.Meta(max_length=128)] | None = None
    permission_mode: AIPermissionMode | None = None


class PageContext(Schema):
    kind: Annotated[str, msgspec.Meta(min_length=1, max_length=64)]
    lesson_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    kb_document_id: uuid.UUID | None = None
    kb_space_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None


class ProjectTaskProposalItem(Schema, kw_only=True):
    title: Annotated[str, msgspec.Meta(min_length=1, max_length=255)]
    description: Annotated[str, msgspec.Meta(max_length=10_000)] | None = None
    acceptance_criteria: Annotated[
        list[Annotated[str, msgspec.Meta(min_length=1, max_length=1000)]],
        msgspec.Meta(min_length=1, max_length=20),
    ]
    status: Annotated[str, msgspec.Meta(pattern=r"^(backlog|ready|in_progress|in_review|done)$")]
    due_at: datetime | None = None
    assignee_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=20)] = []
    depends_on: Annotated[list[int], msgspec.Meta(max_length=50)] = []


class ProjectTaskProposal(Schema, kw_only=True):
    project_id: uuid.UUID
    tasks: Annotated[list[ProjectTaskProposalItem], msgspec.Meta(min_length=1, max_length=50)]
    warnings: Annotated[list[Annotated[str, msgspec.Meta(max_length=500)]], msgspec.Meta(max_length=30)] = []


class MessageJSON(Schema):
    content: Annotated[str, msgspec.Meta(max_length=20000)] = ""
    model: Annotated[str, msgspec.Meta(max_length=128)] | None = None
    permission_mode: AIPermissionMode | None = None
    page_context: PageContext | None = None


class AttachmentResponse(Schema):
    id: uuid.UUID
    filename: str
    mime_type: str
    kind: AIAttachmentKind
    file_format: str
    size_bytes: int
    extraction_note: str | None
    url: str


class ToolCallView(Schema):
    id: str
    name: str
    arguments: Any


class MessageResponse(Schema):
    id: uuid.UUID
    run_id: uuid.UUID | None
    role: AIMessageRole
    kind: str
    content: str | None
    tool_calls: list[ToolCallView]
    tool_call_id: str | None
    tool_name: str | None
    is_error: bool
    attachments: list[AttachmentResponse]
    created_at: datetime


class RunResponse(Schema):
    id: uuid.UUID
    conversation_id: uuid.UUID
    status: AIRunStatus
    model: str
    pending_action: dict[str, Any] | None
    error: str | None
    steps: int
    tool_calls: int
    prompt_tokens: int
    completion_tokens: int
    rollback_status: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    rolled_back_at: datetime | None
    stream_url: str


class ActionResponse(Schema):
    id: uuid.UUID
    run_id: uuid.UUID
    tool_call_id: str
    method: str
    path: str
    description: str
    intent: str | None
    response_status: int
    reversibility: str
    note: str | None
    rollback_status: str
    rollback_error: str | None
    rolled_back_at: datetime | None
    created_at: datetime


class ConversationResponse(Schema):
    id: uuid.UUID
    title: str
    model: str
    permission_mode: AIPermissionMode
    created_at: datetime
    updated_at: datetime
    last_run_status: AIRunStatus | None
    runs_count: int
    last_message_preview: str | None


class ConversationDetail(ConversationResponse):
    messages: list[MessageResponse]
    active_run: RunResponse | None


class PostMessageResponse(Schema):
    message: MessageResponse
    run: RunResponse


class RunDetail(RunResponse):
    messages: list[MessageResponse]
    actions: list[ActionResponse]


class RunHistoryItem(RunResponse):
    request: str | None
    actions_total: int
    actions_reversible: int


class Decision(Schema):
    approve: bool
    comment: Annotated[str, msgspec.Meta(max_length=2000)] | None = None
    permission_mode: AIPermissionMode | None = None


class QuestionForm(Schema):
    question: Annotated[str, msgspec.Meta(min_length=1, max_length=2000)]
    options: Annotated[
        list[Annotated[str, msgspec.Meta(min_length=1, max_length=300)]], msgspec.Meta(max_length=10)
    ] = []


class QuestionAnswer(Schema):
    tool_call_id: str
    option: Annotated[str, msgspec.Meta(max_length=300)] | None = None
    text: Annotated[str, msgspec.Meta(max_length=4000)] = ""


class RollbackItem(Schema):
    action_id: uuid.UUID
    description: str
    status: str
    error: str | None


class RollbackResponse(Schema):
    rolled_back: int
    covered: int
    failed: int
    not_reversible: int
    nothing_to_do: int
    items: list[RollbackItem]
    message: MessageResponse | None


# ------------------------------------------------------------------ converters


def attachment_view(a: AIAttachment) -> AttachmentResponse:
    return AttachmentResponse(
        id=a.id,
        filename=a.filename,
        mime_type=a.mime_type,
        kind=a.kind,
        file_format=a.file_format,
        size_bytes=a.size_bytes,
        extraction_note=a.extraction_note,
        url=f"/api/v1/ai/attachments/{a.id}",
    )


def _arguments(raw: str) -> Any:
    try:
        return json.loads(raw)
    except TypeError, ValueError:
        return raw


def message_view(m: AIMessage, attachments: dict[str, AIAttachment] | None = None) -> MessageResponse:
    attachments = attachments or {}
    return MessageResponse(
        id=m.id,
        run_id=m.run_id,
        role=m.role,
        kind=m.kind or "chat",
        content=m.content,
        tool_calls=[
            ToolCallView(id=c["id"], name=c["name"], arguments=_arguments(c["arguments"]))
            for c in m.tool_calls or []
        ],
        tool_call_id=m.tool_call_id,
        tool_name=m.tool_name,
        is_error=m.is_error,
        attachments=[attachment_view(attachments[a]) for a in m.attachment_ids or [] if a in attachments],
        created_at=m.created_at,
    )


def run_fields(run: AIRun, stream_url: str) -> dict[str, Any]:
    return {
        "id": run.id,
        "conversation_id": run.conversation_id,
        "status": run.status,
        "model": run.model,
        "pending_action": run.pending_action,
        "error": run.error,
        "steps": run.steps,
        "tool_calls": run.tool_calls_count,
        "prompt_tokens": run.prompt_tokens,
        "completion_tokens": run.completion_tokens,
        "rollback_status": run.rollback_status or "none",
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "rolled_back_at": run.rolled_back_at,
        "stream_url": stream_url,
    }


def action_view(a: AIAction) -> ActionResponse:
    return ActionResponse(
        id=a.id,
        run_id=a.run_id,
        tool_call_id=a.tool_call_id,
        method=a.method,
        path=a.path,
        description=a.description,
        intent=a.intent,
        response_status=a.response_status,
        reversibility=a.reversibility,
        note=a.note,
        rollback_status=a.rollback_status,
        rollback_error=a.rollback_error,
        rolled_back_at=a.rolled_back_at,
        created_at=a.created_at,
    )


def to_builtins(value: Any) -> Any:
    return msgspec.to_builtins(value)


def stream_url(run: AIRun) -> str:
    from app.core.security import create_stream_ticket

    ticket = create_stream_ticket(user_id=run.user_id, organization_id=run.organization_id, run_id=run.id)
    return f"/api/v1/ai/runs/{run.id}/events?ticket={ticket}"


def run_view(run: AIRun) -> RunResponse:
    return RunResponse(**run_fields(run, stream_url(run)))
