"""AI agent endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get, post
from litestar.connection import Request
from litestar.di import Provide
from litestar.params import Parameter
from litestar.response import ServerSentEvent
from sqlalchemy.ext.asyncio import AsyncSession

from pydantic import ValidationError as PydanticValidationError

from app.ai.agent import run_agent_streaming
from app.ai.attachments import (
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    Attachment,
    process_attachments,
)
from app.ai.service import get_ai_session_detail, list_ai_sessions, resolve_model
from app.api.dtos import (
    AiActionLogResponse,
    AiAttachmentLimits,
    AiExecuteRequest,
    AiModelInfo,
    AiModelsResponse,
    AiSessionDetailResponse,
    AiSessionResponse,
    PaginatedAiSessions,
)
from app.api.errors import ValidationError
from app.auth.guards import load_user
from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


async def _read_execute_request(
    request: Request,
) -> tuple[AiExecuteRequest, list[Attachment]]:
    """Parse a JSON or multipart ``/ai/execute`` body into request + files."""
    files: list[Attachment] = []
    try:
        if request.content_type[0] == "multipart/form-data":
            form = await request.form()
            raw = {"prompt": form.get("prompt"), "model": form.get("model") or None}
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
    async def execute(self, request: Request, user: User) -> ServerSentEvent:
        """Send a natural-language instruction to the AI agent.

        Accepts JSON (``{"prompt", "model"?}``) or ``multipart/form-data`` with
        ``prompt``, optional ``model`` and any number of ``files`` (images and
        documents: pdf, docx, xlsx, pptx, csv, txt, …). What a model accepts is
        listed per model in ``GET /ai/models``.

        Returns an SSE stream: ``thinking``, ``tool_call``, ``tool_result``,
        ``done`` and ``error`` events. Each tool execution commits
        independently — if the stream is interrupted, completed actions
        remain committed.
        """
        # Only admins can use the AI agent.
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError

            raise AuthorizationError("Only admins can use the AI agent")

        data, files = await _read_execute_request(request)
        settings = get_settings()

        if data.model is not None and data.model not in settings.ai_available_models:
            raise ValidationError(
                f"Unknown model '{data.model}'. "
                f"Available: {', '.join(settings.ai_available_models)}"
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
        )
        return ServerSentEvent(content=generator)

    @get("/models")
    async def list_models(self, user: User) -> AiModelsResponse:
        """Models the agent can run on, what each accepts, and attachment limits."""
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError

            raise AuthorizationError("Only admins can use the AI agent")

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
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError

            raise AuthorizationError("Only admins can view AI sessions")

        sessions, total = await list_ai_sessions(
            session,
            organization_id=user.organization_id,
            limit=limit,
            offset=offset,
        )
        return PaginatedAiSessions(
            items=[
                AiSessionResponse(
                    id=str(s.id),
                    status=s.status,
                    model=s.model,
                    prompt=s.prompt,
                    turns=s.turns,
                    total_tokens=s.total_tokens,
                    summary=s.summary,
                    error=s.error,
                    created_at=s.created_at.isoformat() if s.created_at else None,
                    completed_at=s.completed_at.isoformat() if s.completed_at else None,
                )
                for s in sessions
            ],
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
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError

            raise AuthorizationError("Only admins can view AI sessions")

        detail = await get_ai_session_detail(
            session,
            organization_id=user.organization_id,
            session_id=session_id,
        )
        if detail is None:
            from app.api.errors import NotFoundError

            raise NotFoundError("AI session not found")

        ai_session, actions = detail
        return AiSessionDetailResponse(
            id=str(ai_session.id),
            status=ai_session.status,
            model=ai_session.model,
            prompt=ai_session.prompt,
            turns=ai_session.turns,
            total_tokens=ai_session.total_tokens,
            summary=ai_session.summary,
            error=ai_session.error,
            created_at=ai_session.created_at.isoformat() if ai_session.created_at else None,
            completed_at=ai_session.completed_at.isoformat() if ai_session.completed_at else None,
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
