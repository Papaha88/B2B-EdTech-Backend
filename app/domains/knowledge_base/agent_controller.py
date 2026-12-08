"""Agent rules and skills of a knowledge base: overview, creation, skill text and AI proposals."""

import uuid

from litestar import Controller, Request, get, post
from litestar.datastructures import State
from litestar.security.jwt import Token
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.db.base import KBDocumentKind
from app.db.models import KBDocument
from app.domains.knowledge_base import access, agent_docs, views
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.schemas import (
    AgentDocumentResponse,
    AgentOverviewResponse,
    DocumentResponse,
    MemoryProposalCreate,
    ProposalResponse,
    SkillContentResponse,
    SkillCreate,
)


def _agent_document(
    document: KBDocument, capabilities: list[str], by_ai: set[uuid.UUID]
) -> AgentDocumentResponse:
    return AgentDocumentResponse(
        id=document.id,
        kind="agent_rules" if document.kind == KBDocumentKind.agent_rules else "agent_skill",
        title=document.title,
        summary=document.summary,
        updated_at=document.updated_at,
        updated_by_ai=document.id in by_ai,
        capabilities=capabilities,
    )


class KBAgentController(Controller):
    path = "/kb"
    tags = ["Knowledge base"]

    @get("/spaces/{space_id:uuid}/agent", summary="Agent rules and skills of a knowledge base")
    async def overview(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> AgentOverviewResponse:
        space, _ = await access.get_space(db_session, current_user, space_id)
        rules, skills = await agent_docs.overview(db_session, current_user, space)
        documents = [d for d in (rules, *skills) if d is not None]
        by_ai = await agent_docs.updated_by_ai(db_session, [d.id for d in documents])
        who = await access.principal(db_session, current_user)
        return AgentOverviewResponse(
            rules=_agent_document(rules, who.capabilities(space.id, rules.path), by_ai) if rules else None,
            skills=[_agent_document(s, who.capabilities(space.id, s.path), by_ai) for s in skills],
        )

    @post(
        "/spaces/{space_id:uuid}/agent/rules",
        status_code=200,
        summary="The rules page of a knowledge base, created if missing (edit)",
    )
    async def ensure_rules(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID
    ) -> DocumentResponse:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.edit)
        document = await agent_docs.ensure_rules(db_session, current_user, space)
        document, level = await access.get_document(db_session, current_user, document.id)
        return await views.document(db_session, current_user, document, level)

    @post("/spaces/{space_id:uuid}/agent/skills", summary="Create a skill of a knowledge base (edit)")
    async def create_skill(
        self, db_session: AsyncSession, current_user: CurrentUser, space_id: uuid.UUID, data: SkillCreate
    ) -> DocumentResponse:
        space, _ = await access.get_space(db_session, current_user, space_id, Level.edit)
        document = await agent_docs.create_skill(
            db_session, current_user, space, title=data.title, summary=data.summary, markdown=data.markdown
        )
        document, level = await access.get_document(db_session, current_user, document.id)
        return await views.document(db_session, current_user, document, level)

    @get("/agent/skills/{skill_id:uuid}", summary="Text of a skill as Markdown (read)")
    async def skill(
        self, db_session: AsyncSession, current_user: CurrentUser, skill_id: uuid.UUID
    ) -> SkillContentResponse:
        document, markdown = await agent_docs.read_skill(db_session, current_user, skill_id)
        return SkillContentResponse(
            id=document.id,
            space_id=document.space_id,
            title=document.title,
            summary=document.summary,
            markdown=markdown,
        )

    @post(
        "/spaces/{space_id:uuid}/agent/proposals",
        status_code=201,
        summary="Propose new content of the rules or a skill (pending until someone applies it)",
    )
    async def propose(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        space_id: uuid.UUID,
        data: MemoryProposalCreate,
        request: Request[CurrentUser, Token, State],
    ) -> ProposalResponse:
        proposal, document, level = await agent_docs.propose(
            db_session,
            current_user,
            space_id,
            target_id=data.target_id,
            title=data.title,
            summary=data.summary,
            markdown=data.markdown,
            reason=data.reason,
        )
        can_approve = (await access.principal(db_session, current_user)).permits(
            document.space_id, Level.approve, document.path
        )
        return views.proposal(proposal, level, can_approve=can_approve)
