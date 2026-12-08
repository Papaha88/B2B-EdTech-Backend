"""Proposed changes: read, apply (approve level), reject; internal endpoints of the collab service."""

import base64
import binascii
import hmac
import uuid

from litestar import Controller, get, post, put
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers.base import BaseRouteHandler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import EDITABLE_DOCUMENT_KINDS
from app.db.models import KBDocument, KBSpace
from app.domains.knowledge_base import access, agent_docs, contents, proposals, views
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.collab import SECRET_HEADER
from app.domains.knowledge_base.schemas import (
    CollabState,
    CollabStore,
    CollabStored,
    ProposalApply,
    ProposalResponse,
)


class KBProposalController(Controller):
    path = "/kb/proposals"
    tags = ["Knowledge base"]

    @get("/{proposal_id:uuid}", summary="A proposed change with its operations")
    async def get_proposal(
        self, db_session: AsyncSession, current_user: CurrentUser, proposal_id: uuid.UUID
    ) -> ProposalResponse:
        proposal, document, level = await proposals.get(db_session, current_user, proposal_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        return views.proposal(proposal, level, can_approve=can_approve)

    @post(
        "/{proposal_id:uuid}/apply", status_code=200, summary="Apply all or some operations (approve level)"
    )
    async def apply(
        self, db_session: AsyncSession, current_user: CurrentUser, proposal_id: uuid.UUID, data: ProposalApply
    ) -> ProposalResponse:
        """Operations whose block changed since the proposal get the `conflict` status and are not applied;
        if nothing could be applied the answer is 409 PROPOSAL_CONFLICT."""
        proposal = await proposals.apply(db_session, current_user, proposal_id, data.operation_ids)
        return views.proposal(proposal, Level.approve, can_approve=True)

    @post("/{proposal_id:uuid}/reject", status_code=200, summary="Reject a proposal (approver or its author)")
    async def reject(
        self, db_session: AsyncSession, current_user: CurrentUser, proposal_id: uuid.UUID
    ) -> ProposalResponse:
        proposal = await proposals.reject(db_session, current_user, proposal_id)
        _, document, level = await proposals.get(db_session, current_user, proposal_id)
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        await agent_docs.discard_unused_skill(db_session, current_user, proposal)
        return views.proposal(proposal, level, can_approve=can_approve)


def collab_guard(connection: ASGIConnection[BaseRouteHandler, None, None, None], _: BaseRouteHandler) -> None:
    secret = get_settings().collab_internal_secret
    given = connection.headers.get(SECRET_HEADER, "")
    if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
        raise NotAuthorizedException("Invalid collab secret")


async def _page(session: AsyncSession, document_id: uuid.UUID) -> KBDocument:
    document = await session.scalar(
        select(KBDocument)
        .join(KBSpace, KBSpace.id == KBDocument.space_id)
        .where(
            KBDocument.id == document_id,
            KBDocument.kind.in_(EDITABLE_DOCUMENT_KINDS),
            KBDocument.archived_at.is_(None),
            KBSpace.archived_at.is_(None),
        )
    )
    if document is None:
        raise NotFoundError("Document not found")
    return document


class KBCollabInternalController(Controller):
    path = "/internal/kb/documents"
    tags = ["Knowledge base (internal)"]
    guards = [collab_guard]
    include_in_schema = False

    @get("/{document_id:uuid}/state", summary="Stored state of a page for the collab service")
    async def load_state(self, db_session: AsyncSession, document_id: uuid.UUID) -> CollabState:
        document = await _page(db_session, document_id)
        content = await contents.get_content(db_session, document.id, with_state=True)
        state = base64.b64encode(content.ydoc_state).decode() if content.ydoc_state else None
        return CollabState(
            kind=str(document.kind.value), content=dict(content.content_json), ydoc_state=state
        )

    @put("/{document_id:uuid}/state", summary="Store the state of a page held by the collab service")
    async def store_state(
        self, db_session: AsyncSession, document_id: uuid.UUID, data: CollabStore
    ) -> CollabStored:
        contents.check_size(len(data.ydoc_state) * 3 // 4)
        try:
            state = base64.b64decode(data.ydoc_state, validate=True)
        except binascii.Error:
            raise ValidationError.single("ydoc_state", "INVALID_STATE", "ydoc_state must be base64") from None
        await _page(db_session, document_id)
        stored = await contents.store_state(
            db_session,
            document_id,
            ydoc_state=state,
            content_json=data.content,
            editor_ids=data.editor_ids,
            checkpoint_now=data.checkpoint,
        )
        return CollabStored(revision=stored.revision, version_number=stored.version_number)
