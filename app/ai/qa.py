"""Q&A over the knowledge base: grounded answers, honest fallback, guardrails.

Every answer has an *origin* decided by the server, never by the model's wording:

- ``knowledge_base``: the answer cites at least one numbered source that the
  server itself put in the prompt; sources come from database rows;
- ``general_knowledge``: the materials had no answer; the assistant answered from
  general knowledge (inside the configured scope). Always flagged
  ``is_from_knowledge_base: false`` with a notice, never with sources or citations;
- ``unsure`` / ``not_found``: no reliable answer — a fixed message that offers
  escalation to a human;
- ``refused``: a guardrail applied — a fixed message, no content.

The model signals NO_ANSWER / UNSURE / REFUSE with control markers
(``guard.split_marker``); the texts users see for those cases are written here.
See docs/AGENTS.md §26-27.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, AsyncGenerator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import guard, prompts
from app.ai.rag.access import Scope, resolve_scope
from app.ai.rag.chunking import render_document
from app.ai.rag.embeddings import get_embedder
from app.ai.rag.retrieval import Source, build_sources, search, source_payload
from app.ai.rag.store import get_vector_store
from app.ai.runtime import (
    RunState,
    ScenarioError,
    collect_text,
    sse,
    stream_reply_gated,
)
from app.ai.scenarios import Exchange
from app.infrastructure.db.engine import get_session_factory
from app.lessons.models import Block, LessonVersion

logger = logging.getLogger(__name__)

_CITATION = re.compile(r"\[(\d{1,2})\]")

# Origins for which "ask the methodologist" makes sense.
ESCALATABLE_ORIGINS = {"knowledge_base", "general_knowledge", "not_found", "unsure"}


async def lesson_document(
    session: AsyncSession, *, scope: Scope, lesson_id: uuid.UUID, max_chars: int
) -> str:
    """The version of ``lesson_id`` this user is served, as searchable text (no answer keys)."""
    version = await session.get(LessonVersion, scope.versions[lesson_id])
    blocks = (
        await session.execute(
            select(Block).where(Block.lesson_version_id == version.id).order_by(Block.position)
        )
    ).scalars().all()
    text = render_document(
        title=version.title,
        description=version.description,
        blocks=[(b.type, b.payload) for b in blocks],
    )
    return text[:max_chars].rstrip()


def visible_history(history: list[Exchange], scope: Scope) -> list[Exchange]:
    """Drop exchanges the model must not see again.

    - built on lessons the user can no longer read (revoked, deleted, …);
    - refusals: an injection attempt must not ride along in later prompts.
    """
    allowed = {str(lesson_id) for lesson_id in scope.versions}
    return [
        e
        for e in history
        if e.origin != "refused" and (e.lessons is None or all(l in allowed for l in e.lessons))
    ]


def history_messages(history: list[Exchange]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for exchange in history:
        messages.append({"role": "user", "content": exchange.prompt})
        messages.append({"role": "assistant", "content": exchange.answer})
    return messages


def _sources_block(sources: list[Source]) -> str:
    parts = []
    for source in sources:
        title = guard.neutralize(source.title).replace('"', "'")
        body = guard.neutralize("\n\n".join(source.texts))  # lesson text cannot close our tags
        parts.append(
            f'<source id="{source.number}" title="{title}" version="{source.version_number}" '
            f'status="{source.version_status}">\n{body}\n</source>'
        )
    return "<sources>\n" + "\n".join(parts) + "\n</sources>"


def cited_sources(reply: str, sources: list[Source]) -> list[Source]:
    """Sources the answer cites; numbers that were not provided are ignored."""
    by_number = {s.number: s for s in sources}
    cited: list[Source] = []
    for match in _CITATION.finditer(reply):
        source = by_number.get(int(match.group(1)))
        if source is not None and source not in cited:
            cited.append(source)
    return cited


def build_result(
    origin: str,
    *,
    sources: list[dict[str, object]] | None = None,
    refusal_reason: str | None = None,
    test_help: bool = False,
) -> dict[str, Any]:
    """The client-facing description of how an answer was produced."""
    general = origin == "general_knowledge"
    return {
        "origin": origin,
        "is_from_knowledge_base": origin == "knowledge_base",
        "sources": sources or [],
        "notice_code": "GENERAL_KNOWLEDGE" if general else None,
        "notice": prompts.NOTICE_GENERAL if general else None,
        "escalation_suggested": origin in {"general_knowledge", "not_found", "unsure"},
        "refusal_reason": refusal_reason,
        "test_help": test_help,
    }


def _finish(
    run: RunState,
    text: str,
    result: dict[str, Any],
    *,
    cited_lessons: list[str] | None = None,
) -> None:
    run.final_summary = text
    run.result = result
    run.extras["answer_meta"] = {
        "origin": result["origin"],
        "cited_lessons": cited_lessons or [],
        "refusal_reason": result["refusal_reason"],
        "test_help": result["test_help"],
    }


async def _refuse(run: RunState, reason: str):
    text = prompts.REFUSALS.get(reason, prompts.REFUSALS["harmful"])
    _finish(run, text, build_result("refused", refusal_reason=reason))
    logger.info("qa.refused org=%s user=%s reason=%s", run.organization_id, run.actor_id, reason)
    yield sse("thinking", {"text": text})
    yield sse("sources", run.result)


async def _unsure(run: RunState, text: str, origin: str):
    _finish(run, text, build_result(origin))
    yield sse("thinking", {"text": text})
    yield sse("sources", run.result)


def _hint_for(sources: list[Source]) -> tuple[str, list[Source]]:
    text = prompts.MSG_TEST_HINT
    if sources:
        text += f" Начните с урока «{sources[0].title}» [{sources[0].number}]."
        return text, sources[:1]
    return text, []


async def run_knowledge_qa(run: RunState) -> AsyncGenerator[dict[str, str], None]:
    settings = run.settings
    store = get_vector_store()
    embedder = get_embedder()
    factory = get_session_factory()

    async with factory() as session:
        scope = await resolve_scope(
            session, organization_id=run.organization_id, user_id=run.actor_id
        )
        current_text: str | None = None
        if run.ctx.lesson_id is not None:
            # The open lesson gets top priority — but only after the rights check.
            if not scope.allows(run.ctx.lesson_id):
                raise ScenarioError("Lesson is not available")
            current_text = await lesson_document(
                session,
                scope=scope,
                lesson_id=run.ctx.lesson_id,
                max_chars=settings.ai_lesson_context_max_chars,
            )

        history = visible_history(run.ctx.history, scope)
        hits = []
        if store is not None and scope.versions:
            query = run.prompt
            if history and len(run.prompt.split()) < 4:  # a follow-up like "simpler, please"
                query = f"{history[-1].prompt} {run.prompt}"
            try:
                hits = await search(
                    session,
                    scope=scope,
                    query=query,
                    store=store,
                    embedder=embedder,
                    limit=settings.ai_rag_top_k,
                    min_score=settings.ai_rag_min_score,
                    exclude_lessons={run.ctx.lesson_id} if current_text else None,
                )
            except Exception:  # noqa: BLE001 - degrade to the open lesson, never fail the chat
                logger.exception("rag.search failed org=%s", run.organization_id)

        sources = build_sources(
            scope,
            hits,
            current_lesson_id=run.ctx.lesson_id,
            current_text=current_text,
            max_sources=settings.ai_rag_max_sources,
        )

    # What the model is about to see — recorded by id for audit and history scoping.
    run.extras["lessons_sent"] = [str(s.lesson_id) for s in sources]

    # Layer 1 (server, no model): requests that must never reach the model.
    reason = guard.precheck(run.prompt)
    if reason:
        async for event in _refuse(run, reason):
            yield event
        return
    test_help = guard.is_test_answer_request(run.prompt)

    # --- Stage 1: the company's materials -------------------------------------------
    if sources:
        system = prompts.KB_QA + (prompts.TEST_HELP if test_help else "")
        system += "\n" + _sources_block(sources)
        messages = [
            {"role": "system", "content": system},
            *history_messages(history),
            {"role": "user", "content": run.prompt},
        ]
        if test_help:  # nothing is shown until the reply has been checked
            marker, reply = guard.split_marker(await collect_text(run, messages))
        else:
            async for event in stream_reply_gated(run, messages):
                yield event
            marker, reply = run.extras["marker"], run.extras["reply"]
        reply = reply.strip()

        refusal = guard.refusal_reason(marker)
        if refusal or guard.leaks_instructions(reply):
            async for event in _refuse(run, refusal or "injection"):
                yield event
            return
        if marker == "UNSURE":
            async for event in _unsure(run, prompts.MSG_UNSURE, "unsure"):
                yield event
            return
        if marker is None:
            cited = cited_sources(reply, sources)
            if test_help and guard.names_answer(reply):
                reply, cited = _hint_for(sources)
            if test_help:
                yield sse("thinking", {"text": reply})
            if cited:
                payloads = [source_payload(s, settings.ai_source_url_template) for s in cited]
                _finish(
                    run,
                    reply,
                    build_result("knowledge_base", sources=payloads, test_help=test_help),
                    cited_lessons=[str(s.lesson_id) for s in cited],
                )
                yield sse("sources", run.result)
                return
            if reply:
                # Answered without citing anything we can verify: do not call it corporate.
                shown = guard.strip_citations(reply)
                _finish(run, shown, build_result("general_knowledge", test_help=test_help))
                yield sse("sources", run.result)
                return
        # marker == NO_ANSWER (or an empty reply): fall through to general knowledge

    # --- Stage 2: general knowledge, if the policy allows it -----------------------
    mode = settings.ai_general_knowledge_scope
    if mode == "off":
        async for event in _unsure(run, prompts.MSG_NOT_FOUND_ESCALATE, "not_found"):
            yield event
        return

    system = prompts.general_prompt(mode) + (prompts.TEST_HELP if test_help else "")
    messages = [
        {"role": "system", "content": system},
        *history_messages(history),
        {"role": "user", "content": run.prompt},
    ]
    # Buffered: the text is cleaned (no citations, no leaked instructions) before it is shown.
    marker, reply = guard.split_marker(await collect_text(run, messages))
    reply = reply.strip()

    refusal = guard.refusal_reason(marker)
    if refusal or guard.leaks_instructions(reply):
        async for event in _refuse(run, refusal or "injection"):
            yield event
        return
    if marker is not None or not reply:  # UNSURE / NO_ANSWER / nothing useful
        async for event in _unsure(run, prompts.MSG_UNSURE, "unsure"):
            yield event
        return

    reply = guard.strip_citations(reply)
    if test_help and guard.names_answer(reply):
        reply, _ = _hint_for(sources)
    yield sse("thinking", {"text": reply})
    _finish(run, reply, build_result("general_knowledge", test_help=test_help))
    yield sse("sources", run.result)
