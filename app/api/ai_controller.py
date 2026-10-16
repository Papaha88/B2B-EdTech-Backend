"""AI agent endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get, post
from litestar.di import Provide
from litestar.params import Body, Parameter
from litestar.response import ServerSentEvent
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import run_agent_streaming
from app.ai.service import get_ai_session_detail, list_ai_sessions
from app.api.dtos import (
    AiActionLogResponse,
    AiExecuteRequest,
    AiSessionDetailResponse,
    AiSessionResponse,
    PaginatedAiSessions,
)
from app.auth.guards import load_user
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class AiController(Controller):
    path = "/ai"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["ai"]

    @post("/execute")
    async def execute(
        self,
        user: User,
        data: Annotated[AiExecuteRequest, Body()],
    ) -> ServerSentEvent:
        """Send a natural-language instruction to the AI agent.

        Returns an SSE stream: ``thinking``, ``tool_call``, ``tool_result``,
        ``done`` and ``error`` events. Each tool execution commits
        independently — if the stream is interrupted, completed actions
        remain committed.
        """
        # Only admins can use the AI agent.
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError

            raise AuthorizationError("Only admins can use the AI agent")

        generator = run_agent_streaming(
            organization_id=user.organization_id,
            actor_id=user.id,
            prompt=data.prompt,
        )
        return ServerSentEvent(content=generator)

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
