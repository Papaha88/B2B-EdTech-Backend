"""AI chat next to a document: questions about it and proposed edits (applied only after approval)."""

import uuid
from datetime import datetime
from typing import Annotated

import msgspec
from litestar import Controller, Request, get, post
from litestar.datastructures import State
from litestar.security.jwt import Token
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.session import get_sessionmaker
from app.domains.assistant.controller import Quota, get_assistant_llm
from app.domains.knowledge_base import access, ai, views
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.schemas import ProposalResponse


class AIMessageIn(Schema, kw_only=True):
    message: Annotated[str, msgspec.Meta(min_length=1, max_length=2000)]
    client_message_id: Annotated[str, msgspec.Meta(min_length=8, max_length=64)] | None = None


class AIMessageOut(Schema, kw_only=True):
    id: uuid.UUID
    role: str
    content: str
    proposal: ProposalResponse | None
    created_at: datetime


class AISendOut(Schema, kw_only=True):
    messages: list[AIMessageOut]
    quota: Quota | None


def _out(items: list[ai.ThreadItem], level: Level, can_approve: bool) -> list[AIMessageOut]:
    return [
        AIMessageOut(
            id=item.message.id,
            role=item.message.role,
            content=item.message.content,
            proposal=views.proposal(item.proposal, level, can_approve=can_approve) if item.proposal else None,
            created_at=item.message.created_at,
        )
        for item in items
    ]


class KBAIController(Controller):
    path = "/kb/documents/{document_id:uuid}/ai"
    tags = ["Knowledge base"]

    @get("/messages", summary="The caller's AI chat about the document")
    async def history(
        self, db_session: AsyncSession, current_user: CurrentUser, document_id: uuid.UUID
    ) -> list[AIMessageOut]:
        document, level = await access.get_document(db_session, current_user, document_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        return _out(await ai.history(db_session, current_user, document_id), level, can_approve)

    @post("/messages", status_code=200, summary="Ask the AI about the document or to change it")
    async def send(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        document_id: uuid.UUID,
        data: AIMessageIn,
        request: Request[CurrentUser, Token, State],
    ) -> AISendOut:
        """Proposed edits are returned as a proposal with block-level operations; a user with the approve
        level applies them (POST /kb/proposals/{id}/apply). Uses the assistant's quota and provider."""
        document, level = await access.get_document(db_session, current_user, document_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        items, quota = await ai.send(
            db_session,
            get_sessionmaker(),
            current_user,
            get_assistant_llm(request.app),
            get_settings(),
            document_id=document_id,
            message=data.message.strip(),
            client_message_id=data.client_message_id,
        )
        return AISendOut(
            messages=_out(items, level, can_approve),
            quota=Quota(**quota) if quota else None,
        )
