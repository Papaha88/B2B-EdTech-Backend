"""Admin AI agent API (/ai/*).

Runs execute in the workers process. Progress is streamed with Server-Sent Events
(`GET /ai/runs/{id}/events`): model tokens, tool calls, human-readable actions, statuses and saved messages.
Every mutating action of the agent is journaled and can be rolled back (per action, run or conversation).
"""

import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Annotated, Any

import msgspec
from litestar import Controller, Litestar, Request, Response, delete, get, patch, post
from litestar.datastructures import UploadFile
from litestar.exceptions import NotAuthorizedException
from litestar.params import Parameter
from litestar.response import ServerSentEvent, ServerSentEventMessage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.auth import load_current_user
from app.core.errors import ConflictError, NotFoundError, ValidationError, field_error
from app.core.permissions import CurrentUser
from app.core.schemas import Limit, Offset, Page
from app.core.security import decode_stream_ticket, decode_token
from app.db.base import AIMessageRole, AIPermissionMode, AIRunStatus
from app.db.models import AIAction, AIAttachment, AIConversation, AIMessage, AIRun
from app.db.session import get_sessionmaker
from app.domains.ai import attachments as files
from app.domains.ai import rollback, service
from app.domains.ai.runtime import publish_messages, publish_run
from app.domains.ai.schemas import (
    ActionResponse,
    AttachmentCapabilities,
    ConversationCreate,
    ConversationDetail,
    ConversationResponse,
    ConversationUpdate,
    Decision,
    MessageJSON,
    MessageResponse,
    ModelResponse,
    ModelsResponse,
    PageContext,
    PostMessageResponse,
    QuestionAnswer,
    RollbackItem,
    RollbackResponse,
    RunDetail,
    RunHistoryItem,
    RunResponse,
    action_view,
    message_view,
    run_fields,
    run_view,
    stream_url,
)
from app.domains.ai.stream import TERMINAL_EVENTS, get_event_bus, notify_queued_safely
from app.domains.ai.tools import ApiGateway, Principal
from app.domains.assistant.providers import agent_provider

TERMINAL_STATUSES = {AIRunStatus.completed, AIRunStatus.failed, AIRunStatus.cancelled}
STREAM_MAX_SECONDS = 30 * 60
STREAM_BLOCK_MS = 15_000


def get_gateway(app: Litestar) -> ApiGateway:
    gateway = getattr(app.state, "ai_gateway", None)
    if gateway is None:
        gateway = ApiGateway(app)
        app.state.ai_gateway = gateway
    return gateway


async def _attachments(session: AsyncSession, conversation_id: uuid.UUID) -> dict[str, AIAttachment]:
    return {
        str(a.id): a
        for a in await session.scalars(
            select(AIAttachment).where(AIAttachment.conversation_id == conversation_id)
        )
    }


async def _messages(
    session: AsyncSession, conversation_id: uuid.UUID, run_id: uuid.UUID | None = None
) -> list[MessageResponse]:
    stmt = select(AIMessage).where(AIMessage.conversation_id == conversation_id)
    if run_id is not None:
        stmt = stmt.where(AIMessage.run_id == run_id)
    rows = list(await session.scalars(stmt.order_by(AIMessage.seq)))
    attachments = await _attachments(session, conversation_id)
    return [message_view(m, attachments) for m in rows]


async def _actions(session: AsyncSession, **filters: Any) -> list[AIAction]:
    stmt = select(AIAction)
    for key, value in filters.items():
        stmt = stmt.where(getattr(AIAction, key) == value)
    return list(await session.scalars(stmt.order_by(AIAction.created_at, AIAction.id)))


async def _conversation(session: AsyncSession, c: AIConversation) -> ConversationResponse:
    last_status = await session.scalar(
        select(AIRun.status).where(AIRun.conversation_id == c.id).order_by(AIRun.created_at.desc()).limit(1)
    )
    runs_count = await session.scalar(
        select(func.count()).select_from(AIRun).where(AIRun.conversation_id == c.id)
    )
    preview = await session.scalar(
        select(AIMessage.content)
        .where(
            AIMessage.conversation_id == c.id,
            AIMessage.role.in_([AIMessageRole.user, AIMessageRole.assistant]),
            AIMessage.content.is_not(None),
            AIMessage.content != "",
        )
        .order_by(AIMessage.seq.desc())
        .limit(1)
    )
    return ConversationResponse(
        id=c.id,
        title=c.title,
        model=c.model,
        permission_mode=c.permission_mode,
        created_at=c.created_at,
        updated_at=c.updated_at,
        last_run_status=last_status,
        runs_count=runs_count or 0,
        last_message_preview=preview[:200] if preview else None,
    )


@dataclass(frozen=True, slots=True)
class MessageInput:
    content: str
    model: str | None
    permission_mode: AIPermissionMode | None
    page_context: PageContext | None
    uploads: list[service.Upload]


def _page_context_field(raw: object) -> PageContext | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValidationError.single(
            "page_context", "VALIDATION_ERROR", "page_context must be a JSON text field"
        )
    try:
        return msgspec.json.decode(raw, type=PageContext)
    except (msgspec.ValidationError, msgspec.DecodeError) as exc:
        raise ValidationError.single("page_context", "VALIDATION_ERROR", str(exc)) from None


async def _read_message_input(request: Request[Any, Any, Any]) -> MessageInput:
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            data = msgspec.json.decode(await request.body(), type=MessageJSON)
        except msgspec.ValidationError as exc:
            raise ValidationError.single(None, "VALIDATION_ERROR", str(exc)) from None
        return MessageInput(data.content, data.model, data.permission_mode, data.page_context, [])
    form = await request.form()
    content = form.get("content") or ""
    model = form.get("model") or None
    raw_mode = form.get("permission_mode") or None
    try:
        permission_mode = AIPermissionMode(raw_mode) if raw_mode is not None else None
    except ValueError:
        raise ValidationError.single(
            "permission_mode", "VALIDATION_ERROR", "Unknown permission mode"
        ) from None
    uploads: list[service.Upload] = []
    for key in ("files", "file"):
        for item in form.getall(key, []):
            if isinstance(item, UploadFile):
                uploads.append(service.Upload(filename=item.filename or "file", content=await item.read()))
    if not isinstance(content, str) or (model is not None and not isinstance(model, str)):
        raise ValidationError.single("content", "VALIDATION_ERROR", "content and model must be text fields")
    page_context = _page_context_field(form.get("page_context"))
    return MessageInput(content, model, permission_mode, page_context, uploads)


def _principal(user: CurrentUser) -> Principal:
    return Principal(user.id, user.organization_id, user.role_code, user.email)


async def _rollback(
    session: AsyncSession,
    request: Request[Any, Any, Any],
    user: CurrentUser,
    actions: list[AIAction],
    *,
    conversation_id: uuid.UUID,
    scope: str,
    target_type: str,
    target_id: uuid.UUID,
) -> RollbackResponse:
    if not actions:
        raise ConflictError(
            "There is nothing to roll back", errors=[field_error(None, "NOTHING_TO_ROLLBACK")]
        )
    await rollback.lock_conversation(session, conversation_id)
    report = await rollback.Rollback(get_sessionmaker(), get_gateway(request.app), _principal(user)).run(
        actions
    )
    await rollback.finish(
        session,
        report,
        conversation_id=conversation_id,
        organization_id=user.organization_id,
        user_id=user.id,
        scope=scope,
        target_type=target_type,
        target_id=target_id,
    )
    return RollbackResponse(
        rolled_back=report.count("rolled_back"),
        covered=report.count("covered"),
        failed=report.count("failed"),
        not_reversible=report.count("not_reversible"),
        nothing_to_do=report.count("nothing_to_do"),
        items=[RollbackItem(**item) for item in report.items],
        message=message_view(report.message) if report.message else None,
    )


class AIController(Controller):
    path = "/ai"
    tags = ["AI agent"]

    # ------------------------------------------------------------- models

    @get("/models")
    async def models(self, db_session: AsyncSession, current_user: CurrentUser) -> ModelsResponse:
        """Available models, supported attachments and composer defaults."""
        catalog = (await agent_provider(db_session, current_user.organization_id)).catalog
        settings = get_settings()
        return ModelsResponse(
            default_model=catalog.default_model,
            default_permission_mode=await service.last_permission_mode(db_session, current_user),
            attachments=AttachmentCapabilities(
                image_extensions=files.IMAGE_EXTENSIONS,
                document_extensions=files.DOCUMENT_EXTENSIONS,
                max_files=settings.ai_max_files_per_message,
                max_file_size_bytes=settings.ai_attachment_max_bytes,
                max_total_size_bytes=settings.ai_message_max_bytes,
            ),
            models=[
                ModelResponse(
                    id=m.id,
                    name=m.display_name,
                    supports_images=m.supports_images,
                    supports_documents=m.supports_documents,
                    supports_tools=m.supports_tools,
                    document_mode=m.document_mode,
                    streaming=m.stream,
                    is_default=m.id == catalog.default_model,
                )
                for m in catalog.models
            ],
        )

    # ------------------------------------------------------------- conversations (session history)

    @get("/conversations")
    async def list_conversations(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Limit = 20,
        offset: Offset = 0,
        search: Annotated[str | None, Parameter(max_length=255)] = None,
    ) -> Page[ConversationResponse]:
        stmt = select(AIConversation).where(
            AIConversation.organization_id == current_user.organization_id,
            AIConversation.user_id == current_user.id,
        )
        if search:
            stmt = stmt.where(AIConversation.title.icontains(search, autoescape=True))
        total = await db_session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await db_session.scalars(
            stmt.order_by(AIConversation.updated_at.desc(), AIConversation.id).limit(limit).offset(offset)
        )
        return Page(
            items=[await _conversation(db_session, c) for c in rows],
            total=total or 0,
            limit=limit,
            offset=offset,
        )

    @post("/conversations")
    async def create_conversation(
        self, db_session: AsyncSession, current_user: CurrentUser, data: ConversationCreate
    ) -> ConversationResponse:
        conversation = await service.create_conversation(
            db_session, current_user, data.title, data.model, data.permission_mode
        )
        return await _conversation(db_session, conversation)

    @get("/conversations/{conversation_id:uuid}")
    async def get_conversation(
        self, db_session: AsyncSession, current_user: CurrentUser, conversation_id: uuid.UUID
    ) -> ConversationDetail:
        c = await service.get_conversation(db_session, current_user, conversation_id)
        active = await service.active_run(db_session, c.id)
        base = await _conversation(db_session, c)
        return ConversationDetail(
            **{f: getattr(base, f) for f in base.__struct_fields__},
            messages=await _messages(db_session, c.id),
            active_run=run_view(active) if active else None,
        )

    @patch("/conversations/{conversation_id:uuid}")
    async def update_conversation(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        conversation_id: uuid.UUID,
        data: ConversationUpdate,
    ) -> ConversationResponse:
        """Rename the conversation or change its model or permission mode (allowed during an active run:
        a new mode applies from the agent's next tool call)."""
        c = await service.get_conversation(db_session, current_user, conversation_id)
        if data.title is not None:
            c.title = data.title.strip()
        if data.model is not None:
            provider = await agent_provider(db_session, current_user.organization_id)
            c.model = provider.catalog.get(data.model).id
        if data.permission_mode is not None:
            service.set_permission_mode(db_session, current_user, c, data.permission_mode)
        await db_session.flush()
        return await _conversation(db_session, c)

    @delete("/conversations/{conversation_id:uuid}")
    async def delete_conversation(
        self, db_session: AsyncSession, current_user: CurrentUser, conversation_id: uuid.UUID
    ) -> None:
        keys = await service.delete_conversation(db_session, current_user, conversation_id)
        await db_session.commit()
        for key in keys:
            await files.remove(key)

    @get("/conversations/{conversation_id:uuid}/runs")
    async def conversation_runs(
        self, db_session: AsyncSession, current_user: CurrentUser, conversation_id: uuid.UUID
    ) -> list[RunHistoryItem]:
        """History of agent runs in a session: the request, status, tokens and how much can be rolled back."""
        c = await service.get_conversation(db_session, current_user, conversation_id)
        runs = list(
            await db_session.scalars(
                select(AIRun).where(AIRun.conversation_id == c.id).order_by(AIRun.created_at.desc())
            )
        )
        items = []
        for run in runs:
            request_text = await db_session.scalar(
                select(AIMessage.content)
                .where(AIMessage.run_id == run.id, AIMessage.role == AIMessageRole.user)
                .order_by(AIMessage.seq)
                .limit(1)
            )
            actions = await _actions(db_session, run_id=run.id)
            items.append(
                RunHistoryItem(
                    **run_fields(run, stream_url(run)),
                    request=request_text,
                    actions_total=len(actions),
                    actions_reversible=sum(
                        1 for a in actions if a.reversibility == "reversible" and a.rollback_status == "none"
                    ),
                )
            )
        return items

    @get("/conversations/{conversation_id:uuid}/actions")
    async def conversation_actions(
        self, db_session: AsyncSession, current_user: CurrentUser, conversation_id: uuid.UUID
    ) -> list[ActionResponse]:
        c = await service.get_conversation(db_session, current_user, conversation_id)
        return [action_view(a) for a in await _actions(db_session, conversation_id=c.id)]

    @post("/conversations/{conversation_id:uuid}/rollback", status_code=200)
    async def rollback_conversation(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        conversation_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> RollbackResponse:
        """Undo everything the agent changed in this session (newest first)."""
        c = await service.get_conversation(db_session, current_user, conversation_id)
        actions = await _actions(db_session, conversation_id=c.id, rollback_status="none")
        return await _rollback(
            db_session,
            request,
            current_user,
            actions,
            conversation_id=c.id,
            scope="всех действий диалога",
            target_type="ai_conversation",
            target_id=c.id,
        )

    # ------------------------------------------------------------- messages and runs

    @post("/conversations/{conversation_id:uuid}/messages", status_code=202)
    async def post_message(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        conversation_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> PostMessageResponse:
        """Send a request to the agent: JSON {content, model?, permission_mode?, page_context?} or multipart
        with `content`, `model?`, `permission_mode?`, `page_context?` (JSON text), `files`.
        `page_context` = {kind, lesson_id?} names the page the request comes from; kind `lesson_player`
        switches the agent to tutor mode (no answers to the lesson's test questions).
        Then follow `run.stream_url` (Server-Sent Events) or poll `GET /ai/runs/{id}`."""
        data = await _read_message_input(request)
        message, run, attachments = await service.post_message(
            db_session,
            current_user,
            conversation_id,
            content=data.content,
            uploads=data.uploads,
            model_id=data.model,
            permission_mode=data.permission_mode,
            page_context=data.page_context,
        )
        await db_session.commit()
        bus = get_event_bus()
        await notify_queued_safely(bus)
        await publish_run(bus, run, "run_status")
        await publish_messages(bus, run.id, [message])
        return PostMessageResponse(
            message=message_view(message, {str(a.id): a for a in attachments}),
            run=run_view(run),
        )

    @get("/runs/{run_id:uuid}")
    async def get_run(
        self, db_session: AsyncSession, current_user: CurrentUser, run_id: uuid.UUID
    ) -> RunDetail:
        run = await service.get_run(db_session, current_user, run_id)
        return RunDetail(
            **run_fields(run, stream_url(run)),
            messages=await _messages(db_session, run.conversation_id, run.id),
            actions=[action_view(a) for a in await _actions(db_session, run_id=run.id)],
        )

    @get("/runs/{run_id:uuid}/actions")
    async def run_actions(
        self, db_session: AsyncSession, current_user: CurrentUser, run_id: uuid.UUID
    ) -> list[ActionResponse]:
        run = await service.get_run(db_session, current_user, run_id)
        return [action_view(a) for a in await _actions(db_session, run_id=run.id)]

    @post("/runs/{run_id:uuid}/confirm", status_code=200)
    async def confirm(
        self, db_session: AsyncSession, current_user: CurrentUser, run_id: uuid.UUID, data: Decision
    ) -> RunResponse:
        """Approve or decline the action or plan the agent is waiting on. Approving a plan requires
        `permission_mode` (default, accept_edits or auto) to execute it with."""
        run, message = await service.decide(
            db_session, current_user, run_id, data.approve, data.comment, data.permission_mode
        )
        await db_session.commit()
        bus = get_event_bus()
        if run.status == AIRunStatus.queued:
            await notify_queued_safely(bus)
        if message is not None:
            await publish_messages(bus, run.id, [message])
        await publish_run(bus, run, "run_status", decision="approved" if data.approve else "rejected")
        return run_view(run)

    @post("/runs/{run_id:uuid}/cancel", status_code=200)
    async def cancel(
        self, db_session: AsyncSession, current_user: CurrentUser, run_id: uuid.UUID
    ) -> RunResponse:
        run, closed = await service.cancel(db_session, current_user, run_id)
        await db_session.commit()
        bus = get_event_bus()
        await publish_messages(bus, run.id, closed)
        if run.status == AIRunStatus.cancelled:
            await publish_run(bus, run, "run_cancelled")
        return run_view(run)

    @post("/runs/{run_id:uuid}/answer", status_code=200)
    async def answer_question(
        self, db_session: AsyncSession, current_user: CurrentUser, run_id: uuid.UUID, data: QuestionAnswer
    ) -> RunResponse:
        run, message = await service.answer_question(
            db_session, current_user, run_id, data.tool_call_id, data.option, data.text
        )
        await db_session.commit()
        bus = get_event_bus()
        if run.status == AIRunStatus.queued:
            await notify_queued_safely(bus)
        await publish_messages(bus, run.id, [message])
        await publish_run(bus, run, "run_status")
        return run_view(run)

    @post("/runs/{run_id:uuid}/rollback", status_code=200)
    async def rollback_run(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        run_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> RollbackResponse:
        """Undo the changes made by one agent run (newest first)."""
        run = await service.get_run(db_session, current_user, run_id)
        actions = await _actions(db_session, run_id=run.id, rollback_status="none")
        return await _rollback(
            db_session,
            request,
            current_user,
            actions,
            conversation_id=run.conversation_id,
            scope="запроса",
            target_type="ai_run",
            target_id=run.id,
        )

    @post("/actions/{action_id:uuid}/rollback", status_code=200)
    async def rollback_action(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        action_id: uuid.UUID,
        request: Request[Any, Any, Any],
    ) -> RollbackResponse:
        """Undo one action. Dependent later actions are not touched."""
        action = await db_session.scalar(
            select(AIAction).where(
                AIAction.id == action_id,
                AIAction.organization_id == current_user.organization_id,
                AIAction.user_id == current_user.id,
            )
        )
        if action is None:
            raise NotFoundError("Action not found")
        if action.rollback_status != "none":
            raise ConflictError(
                "The action was already rolled back", errors=[field_error(None, "ALREADY_ROLLED_BACK")]
            )
        if action.reversibility == "irreversible":
            raise ConflictError(
                "This action cannot be rolled back",
                errors=[field_error(None, "ACTION_NOT_REVERSIBLE", action.note)],
            )
        if action.reversibility == "noop":
            raise ConflictError(
                "The action changed nothing", errors=[field_error(None, "NOTHING_TO_ROLLBACK")]
            )
        return await _rollback(
            db_session,
            request,
            current_user,
            [action],
            conversation_id=action.conversation_id,
            scope="действия",
            target_type="ai_action",
            target_id=action.id,
        )

    @get("/attachments/{attachment_id:uuid}", media_type="application/octet-stream")
    async def download(
        self, db_session: AsyncSession, current_user: CurrentUser, attachment_id: uuid.UUID
    ) -> Response[bytes]:
        attachment = await db_session.scalar(
            select(AIAttachment)
            .join(AIConversation, AIConversation.id == AIAttachment.conversation_id)
            .where(
                AIAttachment.id == attachment_id,
                AIConversation.organization_id == current_user.organization_id,
                AIConversation.user_id == current_user.id,
            )
        )
        if attachment is None:
            raise NotFoundError("Attachment not found")
        content = await files.load(attachment.storage_key)
        return Response(
            content=content,
            media_type=attachment.mime_type,
            headers={
                "Content-Disposition": f'attachment; filename="{attachment.id}.{attachment.file_format}"',
                "Cache-Control": "private, no-store",
            },
        )


# ------------------------------------------------------------------ live stream (SSE)


async def _stream_principal(request: Request[Any, Any, Any], run_id: uuid.UUID, ticket: str | None) -> None:
    if ticket:
        organization_id, user_id, ticket_run = decode_stream_ticket(ticket)
        if ticket_run != run_id:
            raise NotAuthorizedException("The stream ticket belongs to another run")
    else:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise NotAuthorizedException("Authentication required")
        organization_id, user_id = decode_token(header[7:].strip(), "access")
    async with get_sessionmaker()() as session:
        user = await load_current_user(session, organization_id, user_id)
        if user is None:
            raise NotAuthorizedException("Authentication required")
        owned = await session.scalar(
            select(AIRun.id).where(
                AIRun.id == run_id, AIRun.user_id == user.id, AIRun.organization_id == user.organization_id
            )
        )
        if owned is None:
            raise NotFoundError("Run not found")


async def _terminal_snapshot(run_id: uuid.UUID) -> AIRun | None:
    async with get_sessionmaker()() as session:
        run = await session.get(AIRun, run_id)
        return run if run is not None and run.status in TERMINAL_STATUSES else None


class AIStreamController(Controller):
    path = "/ai"
    tags = ["AI agent"]

    @get("/runs/{run_id:uuid}/events", exclude_from_auth=True)
    async def events(
        self,
        request: Request[Any, Any, Any],
        run_id: uuid.UUID,
        ticket: Annotated[str | None, Parameter(description="Stream ticket from run.stream_url")] = None,
        last_event_id: Annotated[str | None, Parameter(max_length=64)] = None,
    ) -> ServerSentEvent:
        """Live events of a run (text/event-stream). Auth: `Authorization: Bearer <access>` or `?ticket=`.

        Events: run_status, step_started, text_delta, reasoning_delta, tool_call_started,
        tool_call_arguments_delta, action_started, action_finished, awaiting_confirmation, message,
        run_completed | run_failed | run_cancelled (the stream ends after these).
        Reconnect with the `Last-Event-ID` header (or `?last_event_id=`) to continue where you stopped."""
        await _stream_principal(request, run_id, ticket)
        resume = request.headers.get("last-event-id") or last_event_id
        bus = get_event_bus()

        async def generate() -> AsyncGenerator[ServerSentEventMessage]:
            after = resume
            started = time.monotonic()
            yield ServerSentEventMessage(data=None, comment="connected", retry=3000)
            while time.monotonic() - started < STREAM_MAX_SECONDS:
                events = await bus.read(run_id, after, STREAM_BLOCK_MS)
                if not events:
                    finished = await _terminal_snapshot(run_id)
                    if (
                        finished is not None
                    ):  # stream expired or an event was lost: close with the final state
                        payload = {"run": msgspec.to_builtins(run_view(finished))}
                        yield ServerSentEventMessage(
                            data=json.dumps(payload, ensure_ascii=False, default=str),
                            event=f"run_{finished.status.value}",
                        )
                        return
                    yield ServerSentEventMessage(data=None, comment="keep-alive")
                    continue
                for event in events:
                    after = event.id
                    yield ServerSentEventMessage(
                        data=json.dumps(event.data, ensure_ascii=False, default=str),
                        event=event.event,
                        id=event.id,
                    )
                    if event.event in TERMINAL_EVENTS:
                        return

        return ServerSentEvent(generate(), headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
