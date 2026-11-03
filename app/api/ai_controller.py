"""AI assistant endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get, post
from litestar.connection import Request
from litestar.di import Provide
from litestar.params import Body, Parameter
from litestar.response import Response, ServerSentEvent
from sqlalchemy.ext.asyncio import AsyncSession

from pydantic import ValidationError as PydanticValidationError

from app.ai.agent import run_agent_streaming
from app.ai.attachments import (
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    Attachment,
    process_attachments,
)
from app.ai.editor import apply_proposal, get_proposal, proposal_to_dict, reject_proposal
from app.ai.escalation import (
    delivery_status,
    escalate_message,
    get_escalation,
    list_escalations,
)
from app.ai.preflight import prepare_scenario
from app.ai.rag.indexer import enqueue_rebuild, index_status
from app.ai.scenarios import (
    ATTACHMENT_ACTIONS,
    SCENARIO_INFO,
    GeneratedBlockType,
)
from app.ai.service import get_ai_session_detail, list_ai_sessions, resolve_model
from app.api.dtos import (
    AiActionLogResponse,
    AiAttachmentLimits,
    AiEscalateRequest,
    AiEscalationJournalItem,
    AiEscalationLesson,
    AiEscalationResponse,
    AiExecuteRequest,
    AiIndexRebuildResponse,
    AiIndexStatusResponse,
    AiModelInfo,
    AiModelsResponse,
    AiProposalApplyResponse,
    AiProposalResponse,
    AiScenarioInfo,
    AiScenariosResponse,
    AiSessionDetailResponse,
    AiSessionResponse,
    PaginatedAiEscalations,
    PaginatedAiSessions,
)
from app.api.errors import AuthorizationError, ConflictError, NotFoundError, ValidationError
from app.audit.service import record_action
from app.events.outbox import emit_event
from app.auth.guards import load_user
from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_db_session
from app.users.models import User

_FORM_FIELDS = ("action_type", "model", "lesson_id", "block_id", "block_type", "conversation_id")


async def _read_execute_request(
    request: Request,
) -> tuple[AiExecuteRequest, list[Attachment]]:
    """Parse a JSON or multipart ``/ai/execute`` body into request + files."""
    files: list[Attachment] = []
    try:
        if request.content_type[0] == "multipart/form-data":
            form = await request.form()
            raw = {"prompt": form.get("prompt")}
            for name in _FORM_FIELDS:
                raw[name] = form.get(name) or None
            raw = {k: v for k, v in raw.items() if v is not None}
            for key in ("files", "file"):
                for upload in form.getall(key, []):
                    if hasattr(upload, "read"):
                        files.append(
                            Attachment(upload.filename or "file", await upload.read())
                        )
        else:
            raw = await request.json()
        return AiExecuteRequest.model_validate(raw), files
    except PydanticValidationError as exc:
        raise ValidationError(
            "Invalid request",
            errors=[
                {"field": ".".join(str(p) for p in e["loc"]), "code": e["type"]}
                for e in exc.errors()
            ],
        ) from exc
    except ValueError as exc:  # malformed JSON
        raise ValidationError("Request body must be valid JSON or multipart form data") from exc


def _require_admin(user: User, message: str = "Only admins can use the AI agent") -> None:
    if user.role_code != "admin":
        raise AuthorizationError(message)


def _session_fields(s) -> dict:
    return dict(
        id=str(s.id),
        status=s.status,
        model=s.model,
        action_type=s.action_type,
        conversation_id=str(s.conversation_id) if s.conversation_id else None,
        lesson_id=str(s.lesson_id) if s.lesson_id else None,
        prompt=s.prompt,
        turns=s.turns,
        total_tokens=s.total_tokens,
        summary=s.summary,
        error=s.error,
        created_at=s.created_at.isoformat() if s.created_at else None,
        completed_at=s.completed_at.isoformat() if s.completed_at else None,
    )


class AiController(Controller):
    path = "/ai"
    # Room for max_files attachments of max size each, plus form overhead.
    request_max_body_size = (
        get_settings().ai_attachments_max_files
        * get_settings().ai_attachment_max_file_size_bytes
        + 1024 * 1024
    )
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["ai"]

    @post("/execute")
    async def execute(self, request: Request, session: AsyncSession, user: User) -> ServerSentEvent:
        """Run an assistant scenario (``action_type``) and stream the result.

        Accepts JSON or ``multipart/form-data`` (``prompt``, ``action_type``,
        ``lesson_id``, ``block_id``, ``block_type``, ``conversation_id``,
        ``model`` and ``files``). ``GET /ai/scenarios`` lists what each
        ``action_type`` needs and who may use it; the default ``agent`` is the
        free-form admin agent. What a model accepts is listed in ``GET /ai/models``.

        Returns an SSE stream: ``session_started``, ``thinking``, ``tool_call``,
        ``tool_result``, ``proposal`` (editor), ``done`` and ``error`` events.
        Each tool execution commits independently — if the stream is interrupted,
        completed actions remain committed.
        """
        data, files = await _read_execute_request(request)
        settings = get_settings()

        ctx = await prepare_scenario(
            session,
            user=user,
            action_type=data.action_type,
            prompt=data.prompt,
            lesson_id=data.lesson_id,
            block_id=data.block_id,
            block_type=data.block_type,
            conversation_id=data.conversation_id,
            model=data.model,
        )

        if data.model is not None and data.model not in settings.ai_available_models:
            raise ValidationError(
                f"Unknown model '{data.model}'. "
                f"Available: {', '.join(settings.ai_available_models)}"
            )
        if files and data.action_type not in ATTACHMENT_ACTIONS:
            raise ValidationError(
                f"action_type '{data.action_type.value}' does not accept attachments",
                errors=[{"field": "files", "code": "ATTACHMENTS_NOT_SUPPORTED"}],
            )

        # Validate attachments up front so the client gets a 422, not a stream error.
        model = await resolve_model(organization_id=user.organization_id, requested=data.model)
        attachments = await process_attachments(
            files,
            capabilities=settings.ai_capabilities_for(model),
            model=model,
            settings=settings,
        )

        generator = run_agent_streaming(
            organization_id=user.organization_id,
            actor_id=user.id,
            prompt=data.prompt,
            model=model,
            attachments=attachments,
            context=ctx,
        )
        return ServerSentEvent(content=generator)

    @get("/scenarios")
    async def list_scenarios(self, user: User) -> AiScenariosResponse:
        """Assistant actions the caller may run and the fields each one needs."""
        is_admin = user.role_code == "admin"
        return AiScenariosResponse(
            scenarios=[
                AiScenarioInfo(action_type=action.value, **info)
                for action, info in SCENARIO_INFO.items()
                if is_admin or info["audience"] == "any"
            ],
            generated_block_types=[t.value for t in GeneratedBlockType],
        )

    @get("/models")
    async def list_models(self, user: User) -> AiModelsResponse:
        """Models the agent can run on, what each accepts, and attachment limits."""
        _require_admin(user)

        settings = get_settings()
        return AiModelsResponse(
            default=settings.ai_model,
            models=[
                AiModelInfo(id=m, capabilities=settings.ai_capabilities_for(m))
                for m in settings.ai_available_models
            ],
            attachments=AiAttachmentLimits(
                max_files=settings.ai_attachments_max_files,
                max_file_size_bytes=settings.ai_attachment_max_file_size_bytes,
                image_extensions=sorted(IMAGE_EXTENSIONS),
                document_extensions=sorted(DOCUMENT_EXTENSIONS),
            ),
        )

    @get("/sessions")
    async def list_sessions(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedAiSessions:
        """Own sessions; admins also see the organization's admin-side sessions.

        Employees' learning chats are never visible to anyone but their author.
        """
        sessions, total = await list_ai_sessions(
            session,
            organization_id=user.organization_id,
            viewer_id=user.id,
            viewer_is_admin=user.role_code == "admin",
            limit=limit,
            offset=offset,
        )
        return PaginatedAiSessions(
            items=[AiSessionResponse(**_session_fields(s)) for s in sessions],
            total=total,
            limit=limit,
            offset=offset,
        )

    @get("/sessions/{session_id:uuid}")
    async def get_session(
        self,
        session: AsyncSession,
        session_id: uuid.UUID,
        user: User,
    ) -> AiSessionDetailResponse:
        detail = await get_ai_session_detail(
            session,
            organization_id=user.organization_id,
            session_id=session_id,
            viewer_id=user.id,
            viewer_is_admin=user.role_code == "admin",
        )
        if detail is None:
            raise NotFoundError("AI session not found")

        ai_session, actions = detail
        return AiSessionDetailResponse(
            **_session_fields(ai_session),
            actions=[
                AiActionLogResponse(
                    turn=a.turn,
                    tool_name=a.tool_name,
                    arguments=a.arguments,
                    result=a.result,
                    error=a.error,
                    created_at=a.created_at.isoformat() if a.created_at else None,
                )
                for a in actions
            ],
        )

    @get("/proposals/{proposal_id:uuid}")
    async def get_proposal_endpoint(
        self, session: AsyncSession, proposal_id: uuid.UUID, user: User
    ) -> AiProposalResponse:
        """An editor suggestion (pending, applied or rejected)."""
        _require_admin(user, "Only admins can use AI editor proposals")
        proposal = await get_proposal(
            session, organization_id=user.organization_id, proposal_id=proposal_id
        )
        return AiProposalResponse(**proposal_to_dict(proposal))

    @post("/proposals/{proposal_id:uuid}/apply", status_code=200)
    async def apply_proposal_endpoint(
        self, session: AsyncSession, proposal_id: uuid.UUID, user: User
    ) -> AiProposalApplyResponse:
        """The author confirms: write the suggestion into the lesson draft.

        Until this is called the lesson is not changed. 409 if the proposal was
        already resolved or the block changed since it was suggested.
        """
        _require_admin(user, "Only admins can use AI editor proposals")
        applied = await apply_proposal(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            proposal_id=proposal_id,
        )
        return AiProposalApplyResponse(**applied)

    @post("/proposals/{proposal_id:uuid}/reject", status_code=200)
    async def reject_proposal_endpoint(
        self, session: AsyncSession, proposal_id: uuid.UUID, user: User
    ) -> AiProposalResponse:
        """The author discards the suggestion; the lesson stays as it was."""
        _require_admin(user, "Only admins can use AI editor proposals")
        rejected = await reject_proposal(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            proposal_id=proposal_id,
        )
        return AiProposalResponse(**rejected)

    @get("/index")
    async def get_index_status(self, session: AsyncSession, user: User) -> AiIndexStatusResponse:
        """State of the company's knowledge-base index (admin)."""
        _require_admin(user, "Only admins can manage the AI index")
        return AiIndexStatusResponse(
            **await index_status(session, organization_id=user.organization_id)
        )

    @post("/index/rebuild", status_code=200)
    async def rebuild_index(self, session: AsyncSession, user: User) -> AiIndexRebuildResponse:
        """Queue a full re-index of the company's lessons (first load, model change).

        Only this company's lessons are queued; indexing runs in the background.
        """
        _require_admin(user, "Only admins can manage the AI index")
        from app.ai.rag.store import rag_enabled

        if not rag_enabled():
            raise ConflictError("Knowledge-base search is not configured")
        enqueued = await enqueue_rebuild(session, organization_id=user.organization_id)
        await emit_event(
            session,
            event_type="ai.index.rebuild_requested",
            aggregate_type="organization",
            aggregate_id=user.organization_id,
            actor_id=user.id,
            organization_id=user.organization_id,
            payload={"lessons": enqueued},
        )
        await record_action(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            action="ai.index.rebuild_requested",
            target_type="organization",
            target_id=user.organization_id,
            metadata={"lessons": enqueued},
        )
        return AiIndexRebuildResponse(enqueued=enqueued)

    @post("/chat/messages/{message_id:uuid}/escalate")
    async def escalate(
        self,
        session: AsyncSession,
        message_id: uuid.UUID,
        user: User,
        data: Annotated[AiEscalateRequest, Body()],
    ) -> Response[AiEscalationResponse]:
        """«Ask the methodologist»: send the question and the assistant's last answer to a human.

        ``message_id`` is the ``session_id`` of the assistant message (from the ``done``
        event). Recipient: the author of the lesson the question is about, otherwise the
        company admins. The record and the emails are created before this returns, so a
        2xx means the server accepted the request; ``status`` then tracks SMTP delivery.
        Sending the same message again returns the existing record (``duplicate: true``,
        200) and sends nothing. 409: the reply cannot be escalated or nobody can receive
        it; 429: daily limit reached.
        """
        escalation, created = await escalate_message(
            session, user=user, message_id=message_id, comment=data.comment
        )
        body = await _escalation_response(session, escalation, duplicate=not created)
        return Response(content=body, status_code=201 if created else 200)

    @get("/chat/messages/{message_id:uuid}/escalation")
    async def get_message_escalation(
        self, session: AsyncSession, message_id: uuid.UUID, user: User
    ) -> AiEscalationResponse:
        """Status of the question sent for this message (404 if none)."""
        escalation = await get_escalation(session, user=user, message_id=message_id)
        return await _escalation_response(session, escalation, duplicate=False)

    @get("/escalations")
    async def escalation_journal(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedAiEscalations:
        """Journal of questions handed to methodologists: the company's for admins, own otherwise."""
        rows, total = await list_escalations(session, user=user, limit=limit, offset=offset)
        items = []
        for escalation, requester in rows:
            base = await _escalation_response(session, escalation, duplicate=False)
            items.append(
                AiEscalationJournalItem(
                    id=base.id,
                    message_id=base.message_id,
                    requester=requester,
                    status=base.status,
                    route=base.route,
                    recipients_count=base.recipients_count,
                    lesson=base.lesson,
                    question=escalation.question,
                    ai_answer=escalation.ai_answer,
                    origin=escalation.origin,
                    comment=escalation.comment,
                    created_at=base.created_at,
                )
            )
        return PaginatedAiEscalations(items=items, total=total, limit=limit, offset=offset)


async def _escalation_response(session, escalation, *, duplicate: bool) -> AiEscalationResponse:
    settings = get_settings()
    lesson = (
        AiEscalationLesson(
            id=str(escalation.lesson_id),
            title=escalation.lesson_title,
            url=settings.ai_source_url_template.format(lesson_id=escalation.lesson_id),
        )
        if escalation.lesson_id
        else None
    )
    return AiEscalationResponse(
        id=str(escalation.id),
        message_id=str(escalation.session_id),
        status=await delivery_status(session, escalation),
        route=escalation.route,
        recipients_count=len(escalation.recipients),
        lesson=lesson,
        comment=escalation.comment,
        created_at=escalation.created_at.isoformat() if escalation.created_at else None,
        duplicate=duplicate,
    )
