"""Chat pipeline.

authorization and role (controller) -> validation -> safe-retry lookup -> thread (owner-checked) ->
provider and quota -> scenario with access-filtered context -> model -> checks and sources ->
persistence and reply.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.errors import NotFoundError, ValidationError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import AIPiiScopeType, utcnow
from app.db.models import AIChatMessage, AIChatThread
from app.domains.ai.llm import LLMClient
from app.domains.ai.pii.client import MaskingLLMClient
from app.domains.ai.pii.session import PiiSession
from app.domains.ai.pii.types import PiiScope
from app.domains.ai.request_events import (
    RequestOutcome,
    emit_request_finished,
    outcome_from_trace,
    record_detached,
)
from app.domains.ai.service import AINotConfiguredError
from app.domains.ai.telemetry import RequestTrace, TracingLLMClient, request_error_kind
from app.domains.assistant import guard, logs, providers, quota
from app.domains.assistant.scenarios import (
    ACTION_TYPES,
    HANDLERS,
    ChatContext,
    GuardRefusal,
    Reply,
    refusal,
)

# free-form user requests; quiz answers, summaries and recommendations are not policed by keywords
GUARDED_ACTIONS = {"qa", "editor_improve", "editor_generate_block", "analytics"}

SCENARIO_LABELS = {
    "qa": "Вопрос по урокам",
    "summarize": "Краткая выжимка урока",
    "quiz_me": "Проверь меня по уроку",
    "editor_improve": "Улучшить текст",
    "editor_generate_block": "Сгенерировать блок",
    "recommend": "Что мне поучить дальше?",
    "analytics": "Аналитика",
}


_handlers: dict[str, Callable[[ChatContext], Awaitable[Reply]]] = dict(HANDLERS)


def register_scenario(
    action_type: str, handler: Callable[[ChatContext], Awaitable[Reply]], *, label: str, guarded: bool
) -> None:
    """Scenarios of other domains (e.g. the knowledge base) plug into the same quotas, guardrails and logs."""
    _handlers[action_type] = handler
    SCENARIO_LABELS[action_type] = label
    if guarded:
        GUARDED_ACTIONS.add(action_type)


@dataclass(slots=True)
class ChatRequest:
    message: str
    action_type: str
    thread_id: uuid.UUID | None
    lesson_id: uuid.UUID | None
    selected_text: str | None
    block_type: str | None
    page_type: str | None
    client_message_id: str | None = None
    kb_document_id: uuid.UUID | None = None


@dataclass(slots=True)
class ChatResult:
    thread_id: uuid.UUID
    message: AIChatMessage
    reply: Reply
    provider_type: str
    quota: dict[str, Any] | None
    duplicate: bool = False


async def get_thread(
    session: AsyncSession, user: CurrentUser, thread_id: uuid.UUID, *, lock: bool = False
) -> AIChatThread:
    stmt = select(AIChatThread).where(
        AIChatThread.id == thread_id,
        AIChatThread.organization_id == user.organization_id,
        AIChatThread.user_id == user.id,
    )
    if lock:
        stmt = stmt.with_for_update()
    thread = await session.scalar(stmt)
    if thread is None:
        raise NotFoundError("Thread not found")
    return thread


def _validate(request: ChatRequest, settings: Settings) -> None:
    if request.action_type not in _handlers:
        raise ValidationError.single(
            "action_type", "UNKNOWN_ACTION_TYPE", f"action_type: {', '.join(ACTION_TYPES)}"
        )
    if len(request.message) > settings.ai_assistant_message_max_chars:
        raise ValidationError.single(
            "message",
            "MESSAGE_TOO_LONG",
            f"Сообщение длиннее {settings.ai_assistant_message_max_chars} символов",
        )
    if request.selected_text and len(request.selected_text) > settings.ai_assistant_selected_text_max_chars:
        raise ValidationError.single(
            "context.selected_text",
            "SELECTED_TEXT_TOO_LONG",
            f"Выделенный текст длиннее {settings.ai_assistant_selected_text_max_chars} символов",
        )


async def _history(session: AsyncSession, thread_id: uuid.UUID, limit: int) -> list[tuple[str, str]]:
    rows = list(
        await session.scalars(
            select(AIChatMessage)
            .where(AIChatMessage.thread_id == thread_id)
            .order_by(AIChatMessage.seq.desc())
            .limit(limit)
        )
    )
    return [(m.role, m.content) for m in reversed(rows)]


def reply_from_message(message: AIChatMessage) -> Reply:
    """Rebuild the reply that was returned for a stored assistant message."""
    meta = message.meta or {}
    return Reply(
        text=message.content,
        is_from_knowledge_base=message.is_from_knowledge_base,
        sources=list(message.sources or []),
        suggestion=meta.get("suggestion"),
        quiz=meta.get("quiz"),
        origin=meta.get("origin") or "system",
        notice=meta.get("notice"),
        refusal_reason=meta.get("refusal_reason"),
        suggest_escalation=bool(meta.get("suggest_escalation")),
    )


async def _already_answered(
    session: AsyncSession, user: CurrentUser, client_message_id: str
) -> AIChatMessage | None:
    """The assistant message produced for an earlier request with the same client_message_id."""
    question = await session.scalar(
        select(AIChatMessage).where(
            AIChatMessage.user_id == user.id,
            AIChatMessage.organization_id == user.organization_id,
            AIChatMessage.client_message_id == client_message_id,
        )
    )
    if question is None:
        return None
    return await session.scalar(
        select(AIChatMessage).where(
            AIChatMessage.thread_id == question.thread_id,
            AIChatMessage.seq == question.seq + 1,
            AIChatMessage.role == "assistant",
        )
    )


async def send_message(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    user: CurrentUser,
    default_llm: LLMClient,
    settings: Settings,
    request: ChatRequest,
) -> ChatResult:
    request.message = (request.message or "").strip()
    _validate(request, settings)

    # Safe retry: the same client_message_id returns the stored answer — no second user message,
    # no second model call, no second unit of quota.
    if request.client_message_id:
        stored = await _already_answered(session, user, request.client_message_id)
        if stored is not None:
            provider = await providers.resolve(session, user, default_llm)
            current_quota = (
                await quota.status(session, user, provider.limit)
                if provider.provider_type == "default"
                else None
            )
            return ChatResult(
                thread_id=stored.thread_id,
                message=stored,
                reply=reply_from_message(stored),
                provider_type=(stored.meta or {}).get("provider_type") or provider.provider_type,
                quota=current_quota,
                duplicate=True,
            )

    if request.thread_id is not None:
        thread = await get_thread(session, user, request.thread_id, lock=True)
        history = await _history(session, thread.id, settings.ai_assistant_history_messages)
    else:
        thread = AIChatThread(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            user_id=user.id,
            title=(
                request.message.splitlines()[0][:80]
                if request.message
                else SCENARIO_LABELS[request.action_type]
            ),
            lesson_id=None,
            state={},
        )
        history = []

    provider = await providers.resolve(session, user, default_llm)
    on_default = provider.provider_type == "default"
    if on_default and not settings.ai_api_key:
        raise AINotConfiguredError("Set AI_API_KEY to enable the AI assistant")

    trace = RequestTrace()
    pii = PiiSession(
        PiiScope(AIPiiScopeType.assistant_thread, thread.id, user.organization_id, user.id),
        sessionmaker,
        settings,
    )
    ctx = ChatContext(
        session=session,
        user=user,
        llm=MaskingLLMClient(TracingLLMClient(provider.llm, trace), pii),
        settings=settings,
        model=provider.model,
        message=request.message,
        lesson_id=request.lesson_id,
        selected_text=request.selected_text,
        block_type=request.block_type,
        history=history,
        state=dict(thread.state or {}),
        provider_type=provider.provider_type,
        kb_document_id=request.kb_document_id,
    )
    blocked = guard.check_request(request.message) if request.action_type in GUARDED_ACTIONS else None
    current_quota: dict[str, Any] | None = None
    reserved = False
    try:
        if blocked is not None:  # refused without calling the model: costs no quota
            reply = refusal(blocked.reason, lesson_id=None)
        else:
            if on_default:
                # custom providers (BYOK) are not limited by the tariff quota
                current_quota = await quota.reserve(sessionmaker, user, provider.limit)
                reserved = provider.limit.per_day is not None
            try:
                reply = await _handlers[request.action_type](ctx)
            except GuardRefusal as exc:
                reply = refusal(exc.reason)
        if not reply.origin:
            reply.origin = (
                "knowledge_base"
                if reply.is_from_knowledge_base
                else "generated"
                if reply.suggestion
                else "system"
            )
        latency_ms = trace.elapsed_ms()
        answer = await _persist(
            session, user, thread, request, reply, ctx, latency_ms, provider.provider_type
        )
        emit_request_finished(
            session,
            _chat_outcome(
                trace,
                request,
                ctx,
                conversation_id=thread.id,
                status="refused" if reply.origin == "refused" else "ok",
                latency_ms=latency_ms,
                message_id=answer.id,
                is_from_kb=reply.is_from_knowledge_base,
                origin=reply.origin,
            ),
            organization_id=user.organization_id,
            user_id=user.id,
        )
    except BaseException as exc:
        if not isinstance(exc, ValidationError):
            cancelled = isinstance(exc, asyncio.CancelledError)
            error_kind = None if cancelled else request_error_kind(exc)
            if error_kind == "timeout":
                trace.mark_timeout()
            await record_detached(
                sessionmaker,
                _chat_outcome(
                    trace,
                    request,
                    ctx,
                    conversation_id=request.thread_id,
                    status="cancelled" if cancelled else "timeout" if error_kind == "timeout" else "error",
                    error_kind=error_kind,
                ),
                organization_id=user.organization_id,
                user_id=user.id,
            )
        if reserved:  # errors, timeouts and rejected requests are not charged
            await quota.refund(sessionmaker, user, provider.limit)
        raise
    if reserved and ctx.llm_calls == 0:  # answered by the server itself, the provider was not used
        current_quota = await quota.refund(sessionmaker, user, provider.limit)
    elif on_default and current_quota is None:
        current_quota = await quota.status(session, user, provider.limit)
    return ChatResult(
        thread_id=thread.id,
        message=answer,
        reply=reply,
        provider_type=provider.provider_type,
        quota=current_quota if on_default else None,
    )


def _chat_outcome(
    trace: RequestTrace,
    request: ChatRequest,
    ctx: ChatContext,
    *,
    conversation_id: uuid.UUID | None,
    status: str,
    error_kind: str | None = None,
    latency_ms: int | None = None,
    message_id: uuid.UUID | None = None,
    is_from_kb: bool | None = None,
    origin: str | None = None,
) -> RequestOutcome:
    return outcome_from_trace(
        trace,
        latency_ms=latency_ms,
        request_id=message_id,
        surface="kb_edit" if request.action_type == "kb_edit" else "chat",
        action_type=request.action_type,
        conversation_id=conversation_id,
        provider_type=ctx.provider_type,
        model=ctx.model.id,
        status=status,
        error_kind=error_kind,
        message_id=message_id,
        is_from_kb=is_from_kb,
        origin=origin,
    )


async def _persist(
    session: AsyncSession,
    user: CurrentUser,
    thread: AIChatThread,
    request: ChatRequest,
    reply: Reply,
    ctx: ChatContext,
    latency_ms: int,
    provider_type: str,
) -> AIChatMessage:
    # Nothing is stored before the scenario succeeded: a failed request leaves no half-written turn,
    # so the client can safely repeat it.
    if request.thread_id is None:
        session.add(thread)
        await session.flush()
    seq = (
        await session.scalar(select(func.max(AIChatMessage.seq)).where(AIChatMessage.thread_id == thread.id))
    ) or 0
    context = {
        "page_type": request.page_type,
        "lesson_id": str(request.lesson_id) if request.lesson_id else None,
        "kb_document_id": str(request.kb_document_id) if request.kb_document_id else None,
        "block_type": request.block_type,
        "has_selected_text": bool(request.selected_text),
    }
    session.add(
        AIChatMessage(
            id=uuid.uuid4(),
            thread_id=thread.id,
            organization_id=user.organization_id,
            user_id=user.id,
            seq=seq + 1,
            role="user",
            content=request.message or SCENARIO_LABELS[request.action_type],
            action_type=request.action_type,
            context=context,
            client_message_id=request.client_message_id,
        )
    )
    meta: dict[str, Any] = {
        "provider_type": provider_type,
        "model": ctx.model.id if provider_type == "default" else "custom",
        "prompt_tokens": ctx.prompt_tokens,
        "completion_tokens": ctx.completion_tokens,
        "llm_calls": ctx.llm_calls,
        "latency_ms": latency_ms,
        "origin": reply.origin,
    }
    if reply.notice:
        meta["notice"] = reply.notice
    if reply.refusal_reason:
        meta["refusal_reason"] = reply.refusal_reason
    if reply.suggest_escalation:
        meta["suggest_escalation"] = True
    if reply.suggestion is not None:
        meta["suggestion"] = reply.suggestion
    if reply.quiz is not None:
        meta["quiz"] = reply.quiz
    answer = AIChatMessage(
        id=uuid.uuid4(),
        thread_id=thread.id,
        organization_id=user.organization_id,
        user_id=user.id,
        seq=seq + 2,
        role="assistant",
        content=reply.text,
        action_type=request.action_type,
        context=context,
        is_from_knowledge_base=reply.is_from_knowledge_base,
        sources=reply.sources,
        meta=meta,
    )
    session.add(answer)
    if reply.state is not None:
        thread.state = reply.state
    if reply.lesson_id is not None:
        thread.lesson_id = reply.lesson_id
    thread.updated_at = utcnow()
    await session.flush()
    logs.add_log(
        session,
        user=user,
        answer=answer,
        prompt=request.message or SCENARIO_LABELS[request.action_type],
        provider_type=provider_type,
        tokens_used=ctx.prompt_tokens + ctx.completion_tokens,
        latency_ms=latency_ms,
        origin=reply.origin,
    )
    emit_event(
        session,
        "ai.chat_message",
        aggregate_type="ai_chat_thread",
        aggregate_id=thread.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={
            "message_id": answer.id,
            "action_type": request.action_type,
            "is_from_knowledge_base": reply.is_from_knowledge_base,
            "origin": reply.origin,
            "refusal_reason": reply.refusal_reason,
            "provider_type": provider_type,
            "sources": [s.get("lesson_id") or s.get("document_id") for s in reply.sources],
            "latency_ms": latency_ms,
        },
    )
    return answer
