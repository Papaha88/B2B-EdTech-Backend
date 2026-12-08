"""Agent run executor: LLM <-> tools loop with live streaming, an action journal and confirmations.

A run is resumable: every step re-reads its state from the database, so a run paused for confirmation
continues from the first tool call of the last assistant message that has no tool result yet.
Everything the user should see live (tokens, tool calls, actions, statuses) is published to the
run's event stream; persisted messages are published as `message` events.
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import msgspec
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.auth import load_current_user
from app.core.errors import AppError, ValidationError
from app.core.events import emit_event
from app.db.base import (
    AIAttachmentKind,
    AIMessageRole,
    AIPermissionMode,
    AIPiiScopeType,
    AIRunStatus,
    UserStatus,
    utcnow,
)
from app.db.models import (
    AIAction,
    AIAttachment,
    AIConversation,
    AIMessage,
    AIRun,
    Organization,
    ProjectMember,
    User,
)
from app.domains.ai import actions as journal
from app.domains.ai import attachments as files
from app.domains.ai import memory, modes, rule_context, tutor
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.errors import action_timeout_message, provider_message
from app.domains.ai.llm import Delta, LLMClient, LLMError, LLMResult, OpenAICompatibleClient
from app.domains.ai.pii.client import MaskingLLMClient
from app.domains.ai.pii.errors import PiiMaskingError
from app.domains.ai.pii.guard import masking_enabled
from app.domains.ai.pii.session import PiiSession
from app.domains.ai.pii.types import PiiScope
from app.domains.ai.prompts import build_system_prompt
from app.domains.ai.run_telemetry import record_segment, segment_queue_wait_ms
from app.domains.ai.schemas import ProjectTaskProposal, QuestionForm, message_view, run_view, to_builtins
from app.domains.ai.stream import RunEventBus, publish_safely
from app.domains.ai.telemetry import RequestTrace, TracingLLMClient
from app.domains.ai.tools import (
    METHODS,
    ApiGateway,
    ApiResult,
    Principal,
    ToolInputError,
    is_destructive,
    normalize_path,
    truncate_json,
)
from app.domains.ai.web import WebToolInputError, execute_web_tool
from app.domains.assistant.providers import CustomEndpointError, agent_provider
from app.domains.projects import service as project_service

logger = logging.getLogger("app.ai.runtime")

IMAGE_CONTEXT_COST = 3_000  # rough character-equivalent of an image when budgeting context
MAX_STORED_BODY_CHARS = 100_000


@dataclass(slots=True)
class AgentDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    llm: LLMClient
    gateway: ApiGateway
    settings: Settings
    bus: RunEventBus


@dataclass(slots=True)
class Snapshot:
    run_id: uuid.UUID
    status: AIRunStatus
    steps: int
    tool_calls_count: int
    pending_action: dict[str, Any] | None
    page_context: dict[str, Any] | None
    kb_space_id: uuid.UUID | None
    model_id: str
    conversation_id: uuid.UUID
    permission_mode: AIPermissionMode
    tutor: bool
    principal: Principal | None
    user_name: str
    org_name: str
    messages: list[AIMessage]
    attachments: dict[str, AIAttachment]
    custom_provider_updated_at: datetime | None = None


@dataclass(slots=True)
class ToolOutcome:
    text: str
    is_error: bool
    action: dict[str, Any] | None = None  # AIAction fields for mutating API calls
    finished: dict[str, Any] | None = None  # extra data for the `action_finished` event


class _Stopped(Exception):
    """The run left the `running` state (cancelled) while we were working."""


# ------------------------------------------------------------------ persistence helpers


async def _next_seq(session: AsyncSession, conversation_id: uuid.UUID) -> int:
    current = await session.scalar(
        select(func.max(AIMessage.seq)).where(AIMessage.conversation_id == conversation_id)
    )
    return (current or 0) + 1


async def add_message(session: AsyncSession, conversation_id: uuid.UUID, **fields: Any) -> AIMessage:
    message = AIMessage(
        id=uuid.uuid4(),
        conversation_id=conversation_id,
        seq=await _next_seq(session, conversation_id),
        **fields,
    )
    session.add(message)
    await session.flush()
    return message


def unanswered_tool_calls(messages: list[AIMessage]) -> tuple[AIMessage | None, list[dict[str, Any]]]:
    last_assistant = next(
        (m for m in reversed(messages) if m.role == AIMessageRole.assistant and m.tool_calls), None
    )
    if last_assistant is None:
        return None, []
    answered = {
        m.tool_call_id for m in messages if m.role == AIMessageRole.tool and m.seq > last_assistant.seq
    }
    return last_assistant, [c for c in last_assistant.tool_calls if c["id"] not in answered]


async def close_dangling_tool_calls(
    session: AsyncSession, conversation_id: uuid.UUID, reason: str
) -> list[AIMessage]:
    """Answer tool calls that will never run, so the history stays a valid tool-calling transcript."""
    messages = list(
        await session.scalars(
            select(AIMessage).where(AIMessage.conversation_id == conversation_id).order_by(AIMessage.seq)
        )
    )
    owner, pending = unanswered_tool_calls(messages)
    closed = []
    for call in pending:
        closed.append(
            await add_message(
                session,
                conversation_id,
                run_id=owner.run_id if owner else None,
                role=AIMessageRole.tool,
                content=json.dumps({"status": "not_executed", "reason": reason}, ensure_ascii=False),
                tool_call_id=call["id"],
                tool_name=call["name"],
                is_error=True,
            )
        )
    return closed


def _run_event(session: AsyncSession, run: AIRun, event_type: str, payload: dict[str, Any]) -> None:
    emit_event(
        session,
        event_type,
        aggregate_type="ai_run",
        aggregate_id=run.id,
        actor_id=run.user_id,
        organization_id=run.organization_id,
        payload={"run_id": run.id, "conversation_id": run.conversation_id, **payload},
    )


async def fail_run(
    session: AsyncSession, run: AIRun, error: str, *, visible_message: str | None = None
) -> list[AIMessage]:
    """Mark the run failed (caller commits and then publishes `run_failed` + returned messages)."""
    added = await close_dangling_tool_calls(session, run.conversation_id, "run failed")
    run.status = AIRunStatus.failed
    run.error = error[:4000]
    run.pending_action = None
    run.finished_at = utcnow()
    if visible_message:
        added.append(
            await add_message(
                session,
                run.conversation_id,
                run_id=run.id,
                role=AIMessageRole.assistant,
                content=visible_message,
                is_error=True,
            )
        )
    _run_event(session, run, "ai.run_failed", {"error": error[:300]})
    return added


async def publish_messages(bus: RunEventBus, run_id: uuid.UUID, messages: list[AIMessage]) -> None:
    for message in messages:
        await publish_safely(bus, run_id, "message", {"message": to_builtins(message_view(message))})


async def publish_run(bus: RunEventBus, run: AIRun, event: str, **extra: Any) -> None:
    await publish_safely(bus, run.id, event, {"run": to_builtins(run_view(run)), **extra})


def _summary(result: ApiResult) -> str | None:
    body = result.body
    if not result.ok:
        if isinstance(body, dict):
            codes = ", ".join(str(e.get("code")) for e in body.get("errors") or [] if isinstance(e, dict))
            return f"{body.get('detail') or body.get('title')}" + (f" ({codes})" if codes else "")
        return f"HTTP {result.status}"
    if isinstance(body, dict):
        if isinstance(body.get("items"), list):
            return f"{len(body['items'])} из {body.get('total', len(body['items']))}"
        if isinstance(body.get("blocks"), list) and "version" in body:  # reordered draft
            return f"блоков: {len(body['blocks'])}, ревизия черновика {body['version']}"
        if "type" in body and "position" in body and "payload" in body:  # a lesson block
            hint = journal.block_hint(body["type"], body["payload"])
            return f"{journal.block_label(body['type'])} №{body['position']}" + (
                f": «{hint}»" if hint else ""
            )
        label = body.get("title") or body.get("name") or body.get("email")
        return f"{label} (id={body.get('id')})" if label and body.get("id") else label or None
    if isinstance(body, list):
        return f"{len(body)} шт."
    return None


def _storable(value: Any) -> Any:
    if value is None:
        return None
    text = json.dumps(value, ensure_ascii=False, default=str)
    return json.loads(text) if len(text) <= MAX_STORED_BODY_CHARS else {"truncated": True, "chars": len(text)}


class DeltaForwarder:
    """Coalesces streamed model output into reasonably sized events."""

    FLUSH_CHARS = 64
    FLUSH_SECONDS = 0.08

    def __init__(self, bus: RunEventBus, run_id: uuid.UUID, step: int) -> None:
        self.bus = bus
        self.run_id = run_id
        self.step = step
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.args: dict[int, list[str]] = {}
        self.ids: dict[int, str | None] = {}
        self.last_flush = time.monotonic()

    def _size(self) -> int:
        return (
            sum(map(len, self.text))
            + sum(map(len, self.reasoning))
            + sum(sum(map(len, p)) for p in self.args.values())
        )

    async def __call__(self, delta: Delta) -> None:
        if delta.kind == "tool_call":
            await self.flush()
            self.ids[delta.index] = delta.tool_call_id
            await publish_safely(
                self.bus,
                self.run_id,
                "tool_call_started",
                {
                    "step": self.step,
                    "index": delta.index,
                    "tool_call_id": delta.tool_call_id,
                    "name": delta.name,
                },
            )
            return
        if delta.kind == "text":
            self.text.append(delta.text)
        elif delta.kind == "reasoning":
            self.reasoning.append(delta.text)
        else:
            self.args.setdefault(delta.index, []).append(delta.text)
        if self._size() >= self.FLUSH_CHARS or time.monotonic() - self.last_flush >= self.FLUSH_SECONDS:
            await self.flush()

    async def flush(self) -> None:
        if self.reasoning:
            await publish_safely(
                self.bus, self.run_id, "reasoning_delta", {"step": self.step, "text": "".join(self.reasoning)}
            )
        if self.text:
            await publish_safely(
                self.bus, self.run_id, "text_delta", {"step": self.step, "text": "".join(self.text)}
            )
        for index, parts in self.args.items():
            await publish_safely(
                self.bus,
                self.run_id,
                "tool_call_arguments_delta",
                {
                    "step": self.step,
                    "index": index,
                    "tool_call_id": self.ids.get(index),
                    "delta": "".join(parts),
                },
            )
        self.text, self.reasoning, self.args = [], [], {}
        self.last_flush = time.monotonic()


# ------------------------------------------------------------------ executor


class RunExecutor:
    def __init__(self, deps: AgentDeps, run_id: uuid.UUID) -> None:
        self.trace = RequestTrace()
        self.deps = replace(deps, llm=TracingLLMClient(deps.llm, self.trace))
        self.run_id = run_id
        self.settings = deps.settings
        self.queue_wait_ms: int | None = None
        self._action: str | None = None
        self._pii: PiiSession | None = None
        self._memory: str | None = None
        self._memory_key: tuple[uuid.UUID, ...] | None = None
        self._custom_llm: LLMClient | None = None

    def _pii_session(self, state: Snapshot) -> PiiSession:
        """One label map per conversation, kept in memory for the whole run."""
        assert state.principal is not None
        if self._pii is None:
            scope = PiiScope(
                AIPiiScopeType.agent_conversation,
                state.conversation_id,
                state.principal.organization_id,
                state.principal.user_id,
            )
            self._pii = PiiSession(scope, self.deps.sessionmaker, self.settings)
        return self._pii

    async def _emit(self, event: str, data: dict[str, Any]) -> None:
        await publish_safely(self.deps.bus, self.run_id, event, data)

    async def _locked_run(self, session: AsyncSession) -> AIRun:
        run = await session.scalar(select(AIRun).where(AIRun.id == self.run_id).with_for_update())
        if run is None or run.status != AIRunStatus.running:
            raise _Stopped
        run.heartbeat_at = utcnow()
        return run

    async def snapshot(self) -> Snapshot | None:
        async with self.deps.sessionmaker() as session:
            run = await session.get(AIRun, self.run_id)
            if run is None:
                return None
            conversation = await session.get(AIConversation, run.conversation_id)
            user = await session.get(User, run.user_id)
            org_name = await session.scalar(
                select(Organization.name).where(Organization.id == run.organization_id)
            )
            messages = list(
                await session.scalars(
                    select(AIMessage)
                    .where(AIMessage.conversation_id == run.conversation_id)
                    .order_by(AIMessage.seq)
                )
            )
            attachments = {
                str(a.id): a
                for a in await session.scalars(
                    select(AIAttachment).where(AIAttachment.conversation_id == run.conversation_id)
                )
            }
            principal = None
            if user is not None and user.status == UserStatus.active:
                principal = Principal(user.id, user.organization_id, user.role_code, user.email)
            return Snapshot(
                run_id=run.id,
                status=run.status,
                steps=run.steps,
                tool_calls_count=run.tool_calls_count,
                pending_action=run.pending_action,
                page_context=run.page_context,
                kb_space_id=run.kb_space_id,
                model_id=run.model or (conversation.model if conversation else ""),
                conversation_id=run.conversation_id,
                permission_mode=conversation.permission_mode if conversation else AIPermissionMode.default,
                tutor=tutor.is_active(run.page_context),
                principal=principal,
                user_name=user.full_name if user else "",
                org_name=org_name or "",
                messages=messages,
                attachments=attachments,
                custom_provider_updated_at=run.custom_provider_updated_at,
            )

    async def _heartbeat(self) -> None:
        """Keeps a live run fresh while the model or a tool works, so it is never taken for a dead one."""
        while True:
            await asyncio.sleep(self.settings.ai_heartbeat_interval_seconds)
            try:
                async with self.deps.sessionmaker() as session, session.begin():
                    await session.execute(
                        update(AIRun)
                        .where(AIRun.id == self.run_id, AIRun.status == AIRunStatus.running)
                        .values(heartbeat_at=utcnow())
                    )
            except Exception:
                logger.warning("heartbeat of AI run %s failed", self.run_id, exc_info=True)

    async def execute(self) -> None:
        heartbeat = asyncio.create_task(self._heartbeat(), name=f"ai-run-heartbeat-{self.run_id}")
        try:
            await self._execute()
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            if isinstance(self._custom_llm, OpenAICompatibleClient):
                await self._custom_llm.aclose()

    async def _execute(self) -> None:
        try:
            async with self.deps.sessionmaker() as session:
                run = await session.get(AIRun, self.run_id)
                if run is not None:
                    self.queue_wait_ms = segment_queue_wait_ms(run)
                    await publish_run(self.deps.bus, run, "run_status")
            await self._loop()
        except _Stopped:
            closed: list[AIMessage] = []
            async with self.deps.sessionmaker() as session, session.begin():
                run = await session.get(AIRun, self.run_id, with_for_update=True)
                if run is not None and run.status == AIRunStatus.cancelled:
                    closed = await close_dangling_tool_calls(
                        session, run.conversation_id, "cancelled by the user"
                    )
            await publish_messages(self.deps.bus, self.run_id, closed)
        except Exception:
            logger.exception("AI run %s crashed", self.run_id)
            message = "Внутренняя ошибка агента. Попробуйте ещё раз."
            await self._fail(message, message)
        await record_segment(
            self.deps.sessionmaker, self.run_id, self.trace, queue_wait_ms=self.queue_wait_ms
        )

    async def _fail(self, error: str, visible: str | None = None) -> None:
        added: list[AIMessage] = []
        run: AIRun | None = None
        async with self.deps.sessionmaker() as session, session.begin():
            run = await session.get(AIRun, self.run_id, with_for_update=True)
            if run is None or run.status != AIRunStatus.running:
                return
            added = await fail_run(session, run, error, visible_message=visible)
        await publish_messages(self.deps.bus, self.run_id, added)
        await publish_run(self.deps.bus, run, "run_failed", error=error[:500])

    async def _loop(self) -> None:
        while True:
            state = await self.snapshot()
            if state is None or state.status != AIRunStatus.running:
                if state is not None and state.status == AIRunStatus.cancelled:
                    raise _Stopped
                return
            if state.principal is None:
                await self._fail(
                    "The requesting user is no longer active",
                    "Запрос остановлен: учётная запись пользователя неактивна.",
                )
                return
            async with self.deps.sessionmaker() as session:
                provider = await agent_provider(session, state.principal.organization_id)
            if provider.revision != state.custom_provider_updated_at:
                message = "Настройки провайдера ИИ изменились. Отправьте новый запрос."
                await self._fail(message, message)
                return
            try:
                model = provider.catalog.get(state.model_id)
                if provider.row is not None and self._custom_llm is None:
                    self._custom_llm = await provider.client()
            except ValidationError:
                await self._fail("Configured model is no longer available", "Модель недоступна.")
                return
            except CustomEndpointError as exc:
                await self._fail(exc.detail, exc.detail)
                return

            _, pending = unanswered_tool_calls(state.messages)
            if pending:
                call = next((c for c in pending if c["name"] == "ask_user"), pending[0])
                decision = None
                if call["name"] == "propose_project_tasks":
                    if await self._present_task_plan(state, call):
                        return
                    continue
                if state.permission_mode == AIPermissionMode.plan and call["name"] == "call_api":
                    args = _safe_args(call["arguments"])
                    path = normalize_path(str(args.get("path", "")))
                    method = str(args.get("method", "")).upper()
                    if method == "POST" and path.endswith("/tasks/batch"):
                        await self._started(
                            call, "Создание пачки задач доступно только через подтверждение плана"
                        )
                        await self._save_tool_result(
                            call,
                            ToolOutcome(
                                json.dumps(
                                    {
                                        "error": "Task batches can only be created by approving a proposed plan."
                                    }
                                ),
                                True,
                                finished={"blocked": True},
                            ),
                        )
                        continue
                if self._is_project_task_create_bypass(state, call):
                    await self._started(call, "Создание плана требует отдельного подтверждения")
                    await self._save_tool_result(
                        call,
                        ToolOutcome(
                            json.dumps(
                                {
                                    "error": "Use propose_project_tasks to show and confirm the complete task plan first."
                                }
                            ),
                            True,
                        ),
                    )
                    continue
                if call["name"] == "ask_user":
                    try:
                        form = msgspec.json.decode(call["arguments"], type=QuestionForm)
                        if not form.question.strip() or any(not option.strip() for option in form.options):
                            raise ValueError("Question and options must not be blank")
                    except (ValueError, msgspec.DecodeError) as exc:
                        await self._save_tool_result(call, ToolOutcome(json.dumps({"error": str(exc)}), True))
                        continue
                    async with self.deps.sessionmaker() as session, session.begin():
                        run = await self._locked_run(session)
                        run.status = AIRunStatus.awaiting_confirmation
                        run.pending_action = {
                            "kind": "question",
                            "tool_call_id": call["id"],
                            "question": form.question,
                            "options": list(dict.fromkeys(form.options)),
                        }
                    await publish_run(
                        self.deps.bus, run, "awaiting_confirmation", pending_action=run.pending_action
                    )
                    return
                if call["name"] == modes.EXIT_PLAN_TOOL_NAME:
                    if await self._present_plan(state, call):
                        return
                    continue
                prepared: journal.Prepared | None = None
                operation = modes.operation(call)
                if state.tutor and operation is not None and tutor.is_forbidden(*operation):
                    await self._save_tool_result(call, await self._blocked_in_lesson(call, *operation))
                    continue
                held = await self._held_for_rules(state, call)
                if held is not None:
                    await self._save_tool_result(call, held)
                    continue
                if operation is not None:
                    prepared = await self._prepare(state, call)
                    verdict = modes.gate(state.permission_mode, prepared)
                    if verdict == modes.Gate.block:
                        await self._save_tool_result(call, await self._blocked(call, prepared))
                        continue
                    action = state.pending_action or {}
                    if action.get("tool_call_id") == call["id"] and action.get("decision"):
                        decision = action
                    elif verdict == modes.Gate.confirm:
                        await self._await_confirmation(state, call, prepared)
                        return
                self._action = None
                try:
                    async with asyncio.timeout(self.settings.ai_tool_timeout_seconds):
                        outcome = await self._run_tool(state, call, decision, prepared)
                except TimeoutError:
                    description = self._action or call["name"]
                    logger.warning("AI run %s: tool %s timed out", self.run_id, call["name"])
                    message = action_timeout_message(description, self.settings.ai_tool_timeout_seconds)
                    await self._fail(message, message)
                    return
                await self._save_tool_result(call, outcome)
                continue

            if state.steps >= self.settings.ai_max_steps:
                await self._complete(
                    "Достигнут лимит шагов для одного запроса. Напишите «продолжай», чтобы я продолжил."
                )
                return

            messages = await self._llm_messages(state, model)
            step = state.steps + 1
            await self._emit("step_started", {"step": step})
            forwarder = DeltaForwarder(self.deps.bus, self.run_id, step)
            inner = TracingLLMClient(self._custom_llm, self.trace) if self._custom_llm else self.deps.llm
            llm = MaskingLLMClient(inner, self._pii_session(state))
            try:
                result = await llm.complete(
                    model=model,
                    messages=messages,
                    tools=modes.tool_specs(
                        state.permission_mode,
                        project_tasks=bool(
                            state.page_context and state.page_context.get("kind") == "project_tasks"
                        ),
                    )
                    if model.supports_tools
                    else [],
                    on_delta=forwarder,
                )
            except PiiMaskingError as exc:
                await forwarder.flush()
                await self._fail(
                    f"Personal data masking failed: {exc.reason}",
                    "Запрос остановлен: не удалось защитить персональные данные перед отправкой модели. "
                    "Попробуйте ещё раз.",
                )
                return
            except LLMError as exc:
                await forwarder.flush()
                logger.warning("AI run %s: model %s failed (HTTP %s)", self.run_id, model.id, exc.status_code)
                message = provider_message(exc, model.display_name)
                await self._fail(message, message)
                return
            await forwarder.flush()
            if not model.supports_tools:
                result.tool_calls.clear()
                if not result.content:
                    message = "Модель не вернула текстовый ответ."
                    await self._fail(message, message)
                    return
            await self._save_assistant(result)
            if not result.tool_calls:
                await self._complete(None)
                return

    # ------------------------------------------------------------- state transitions

    async def _prepare(self, state: Snapshot, call: dict[str, Any]) -> journal.Prepared:
        args = _safe_args(call["arguments"])
        upload = call["name"] == "upload_attachment"
        assert state.principal is not None
        prepared = await journal.prepare(
            self.deps.gateway,
            state.principal,
            "POST" if upload else str(args.get("method", "")).upper(),
            normalize_path(str(args.get("path", ""))),
            {} if upload else args.get("query") or {},
            None if upload else args.get("body"),
            self._request_id(state),
        )
        attachment = state.attachments.get(str(args.get("attachment_id"))) if upload else None
        if attachment is not None:
            prepared.description = f"{prepared.description}: «{attachment.filename}»"
        return prepared

    @staticmethod
    def _is_project_task_create_bypass(state: Snapshot, call: dict[str, Any]) -> bool:
        if call.get("name") != "call_api" or not state.page_context:
            return False
        if state.page_context.get("kind") != "project_tasks":
            return False
        args = _safe_args(call.get("arguments", "{}"))
        path = normalize_path(str(args.get("path", ""))).rstrip("/")
        method = str(args.get("method", "")).upper()
        return method == "POST" and path.startswith("/api/v1/projects/") and path.endswith("/tasks")

    async def _blocked(self, call: dict[str, Any], prepared: journal.Prepared) -> ToolOutcome:
        await self._started(call, prepared.description, method=prepared.method, path=prepared.path)
        payload = {
            "status": "blocked_by_plan_mode",
            "detail": "Plan mode is active: nothing may be changed. Finish the plan and call exit_plan_mode.",
        }
        return ToolOutcome(
            json.dumps(payload, ensure_ascii=False),
            True,
            finished={"description": prepared.description, "blocked": True},
        )

    async def _blocked_in_lesson(self, call: dict[str, Any], method: str, path: str) -> ToolOutcome:
        description = "Не отвечает на вопросы теста за пользователя"
        await self._started(call, description, method=method, path=path)
        return ToolOutcome(
            tutor.blocked_result(), True, finished={"description": description, "blocked": True}
        )

    async def _present_plan(self, state: Snapshot, call: dict[str, Any]) -> bool:
        """Pause the run with the plan for approval; False when the call was answered right away."""
        if state.permission_mode != AIPermissionMode.plan:
            payload = {
                "status": "not_in_plan_mode",
                "permission_mode": state.permission_mode.value,
                "detail": "The user has already left plan mode: carry on with the task.",
            }
            await self._save_tool_result(call, ToolOutcome(json.dumps(payload, ensure_ascii=False), False))
            return False
        plan = _safe_args(call["arguments"]).get("plan")
        if not isinstance(plan, str) or not plan.strip():
            await self._save_tool_result(
                call, ToolOutcome(json.dumps({"error": "plan must not be empty"}), True)
            )
            return False
        async with self.deps.sessionmaker() as session, session.begin():
            run = await self._locked_run(session)
            run.status = AIRunStatus.awaiting_confirmation
            run.pending_action = {"kind": "plan", "tool_call_id": call["id"], "plan": plan.strip()}
            _run_event(session, run, "ai.confirmation_required", {"action": "одобрение плана"})
        await publish_run(self.deps.bus, run, "awaiting_confirmation", pending_action=run.pending_action)
        return True

    def _validate_task_plan(self, tasks: list[Any]) -> None:
        try:
            project_service.validate_task_plan_dependencies(len(tasks), [task.depends_on for task in tasks])
        except AppError as exc:
            raise ValueError(exc.detail) from None

    async def _present_task_plan(self, state: Snapshot, call: dict[str, Any]) -> bool:
        if state.tutor:
            await self._save_tool_result(
                call, ToolOutcome(json.dumps({"error": "Task planning is unavailable in tutor mode"}), True)
            )
            return False
        page = state.page_context
        if not isinstance(page, dict) or page.get("kind") != "project_tasks":
            await self._save_tool_result(
                call,
                ToolOutcome(
                    json.dumps({"error": "Open a project task page before proposing project tasks"}), True
                ),
            )
            return False
        try:
            proposal = msgspec.json.decode(call["arguments"], type=ProjectTaskProposal)
            if str(proposal.project_id) != str(page.get("project_id")):
                raise ValueError("The proposal project does not match the open project")
            self._validate_task_plan(proposal.tasks)
        except (msgspec.DecodeError, msgspec.ValidationError, ValueError) as exc:
            await self._save_tool_result(
                call, ToolOutcome(json.dumps({"error": str(exc)}, ensure_ascii=False), True)
            )
            return False
        assert state.principal is not None
        error: str | None = None
        run: AIRun | None = None
        async with self.deps.sessionmaker() as session, session.begin():
            acting_user = await load_current_user(
                session, state.principal.organization_id, state.principal.user_id
            )
            if acting_user is None:
                error = "User is no longer active"
            else:
                try:
                    project = await project_service.project(
                        session, acting_user, proposal.project_id, manage=True
                    )
                except AppError as exc:
                    error = str(exc)
                else:
                    member_ids = set(
                        await session.scalars(
                            select(ProjectMember.user_id).where(ProjectMember.project_id == project.id)
                        )
                    )
                    if any(not set(task.assignee_ids) <= member_ids for task in proposal.tasks):
                        error = "Suggested assignees must be project members"
                    else:
                        pending = {
                            "kind": "task_plan",
                            "tool_call_id": call["id"],
                            "project_id": str(project.id),
                            "project_name": project.name,
                            "warnings": proposal.warnings,
                            "tasks": [msgspec.to_builtins(task) for task in proposal.tasks],
                        }
                        run = await self._locked_run(session)
                        run.status = AIRunStatus.awaiting_confirmation
                        run.pending_action = pending
                        _run_event(
                            session,
                            run,
                            "ai.confirmation_required",
                            {"action": "создание плана задач проекта"},
                        )
        if error:
            await self._save_tool_result(
                call, ToolOutcome(json.dumps({"error": error}, ensure_ascii=False), True)
            )
            return False
        assert run is not None
        await publish_run(self.deps.bus, run, "awaiting_confirmation", pending_action=run.pending_action)
        return True

    async def _await_confirmation(
        self, state: Snapshot, call: dict[str, Any], prepared: journal.Prepared
    ) -> None:
        args = _safe_args(call["arguments"])
        run: AIRun | None = None
        async with self.deps.sessionmaker() as session, session.begin():
            run = await self._locked_run(session)
            run.status = AIRunStatus.awaiting_confirmation
            run.pending_action = {
                "tool_call_id": call["id"],
                "tool": call["name"],
                "method": prepared.method,
                "path": prepared.path,
                "query": prepared.query,
                "body": prepared.body,
                "description": prepared.description,
                "intent": _intent(args),
                "reversible": bool(prepared.reversible_hint),
                "note": prepared.spec.note if prepared.spec else None,
            }
            _run_event(session, run, "ai.confirmation_required", {"action": prepared.description})
        await publish_run(self.deps.bus, run, "awaiting_confirmation", pending_action=run.pending_action)

    async def _save_tool_result(self, call: dict[str, Any], outcome: ToolOutcome) -> None:
        action_id: uuid.UUID | None = None
        async with self.deps.sessionmaker() as session, session.begin():
            run = await self._locked_run(session)
            message = await add_message(
                session,
                run.conversation_id,
                run_id=run.id,
                role=AIMessageRole.tool,
                content=outcome.text,
                tool_call_id=call["id"],
                tool_name=call["name"],
                is_error=outcome.is_error,
            )
            if outcome.action is not None:
                action = AIAction(
                    id=uuid.uuid4(),
                    organization_id=run.organization_id,
                    user_id=run.user_id,
                    conversation_id=run.conversation_id,
                    run_id=run.id,
                    tool_call_id=call["id"],
                    **outcome.action,
                )
                session.add(action)
                action_id = action.id
            run.tool_calls_count += 1
            if run.pending_action and run.pending_action.get("tool_call_id") == call["id"]:
                run.pending_action = None
        await self._emit(
            "action_finished",
            {
                "tool_call_id": call["id"],
                "action_id": action_id,
                "ok": not outcome.is_error,
                **(outcome.finished or {}),
            },
        )
        await publish_messages(self.deps.bus, self.run_id, [message])

    async def _save_assistant(self, result: LLMResult) -> None:
        async with self.deps.sessionmaker() as session, session.begin():
            run = await self._locked_run(session)
            message = await add_message(
                session,
                run.conversation_id,
                run_id=run.id,
                role=AIMessageRole.assistant,
                content=result.content or "",
                tool_calls=[
                    {"id": c.id, "name": c.name, "arguments": c.arguments} for c in result.tool_calls
                ],
            )
            run.steps += 1
            run.prompt_tokens += result.prompt_tokens
            run.completion_tokens += result.completion_tokens
        await publish_messages(self.deps.bus, self.run_id, [message])

    async def _complete(self, closing_text: str | None) -> None:
        added: list[AIMessage] = []
        async with self.deps.sessionmaker() as session, session.begin():
            run = await self._locked_run(session)
            if closing_text:
                added.append(
                    await add_message(
                        session,
                        run.conversation_id,
                        run_id=run.id,
                        role=AIMessageRole.assistant,
                        content=closing_text,
                    )
                )
            run.status = AIRunStatus.completed
            run.finished_at = utcnow()
            conversation = await session.get(AIConversation, run.conversation_id)
            if conversation is not None:
                conversation.updated_at = utcnow()
            _run_event(
                session, run, "ai.run_completed", {"steps": run.steps, "tool_calls": run.tool_calls_count}
            )
        await publish_messages(self.deps.bus, self.run_id, added)
        await publish_run(self.deps.bus, run, "run_completed")

    # ------------------------------------------------------------- tools

    async def _run_tool(
        self,
        state: Snapshot,
        call: dict[str, Any],
        decision: dict[str, Any] | None,
        prepared: journal.Prepared | None,
    ) -> ToolOutcome:
        limit = self.settings.ai_tool_result_max_chars
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            await self._started(call, "Некорректный вызов инструмента")
            return ToolOutcome(json.dumps({"error": "arguments must be a JSON object"}), True)
        try:
            match call["name"]:
                case "call_api":
                    return await self._call_api(state, call, args, decision, prepared, limit)
                case "describe_api_operation":
                    method = str(args.get("method", "")).upper()
                    path = normalize_path(str(args.get("path", "")))
                    await self._started(call, f"Изучает API: {method} {path}")
                    described = self.deps.gateway.describe(method, path)
                    return ToolOutcome(truncate_json(described, limit), False)
                case "read_attachment":
                    return await self._read_attachment(state, call, args)
                case "upload_attachment":
                    return await self._upload_attachment(state, call, args, decision, prepared, limit)
                case "load_skill":
                    return await self._load_skill(state, call, args, limit)
                case "propose_memory_update":
                    return await self._propose_memory(state, call, args, limit)
                case "web_search" | "read_url":
                    label = "Ищет в интернете" if call["name"] == "web_search" else "Открывает страницу"
                    await self._started(call, label)
                    if masking_enabled():
                        try:
                            args = await self._pii_session(state).mask_outbound(args)
                        except PiiMaskingError:
                            return ToolOutcome(
                                json.dumps({"error": "web tools are temporarily unavailable"}), True
                            )
                    result = await execute_web_tool(call["name"], args, self.settings)
                    return ToolOutcome(truncate_json(result, limit), "error" in json.loads(result))
                case other:
                    await self._started(call, f"Неизвестный инструмент {other}")
                    return ToolOutcome(json.dumps({"error": f"unknown tool {other}"}), True)
        except ToolInputError as exc:
            return ToolOutcome(json.dumps({"error": str(exc)}, ensure_ascii=False), True)
        except WebToolInputError as exc:
            return ToolOutcome(json.dumps({"error": str(exc)}, ensure_ascii=False), True)

    async def _load_skill(
        self, state: Snapshot, call: dict[str, Any], args: dict[str, Any], limit: int
    ) -> ToolOutcome:
        skill_id = _uuid_arg(args, "skill_id")
        await self._started(call, "Открывает навык")
        assert state.principal is not None
        result = await self.deps.gateway.request(
            state.principal,
            "GET",
            f"/api/v1/kb/agent/skills/{skill_id}",
            request_id=self._request_id(state),
        )
        if not result.ok:
            return ToolOutcome(json.dumps({"error": "skill not found or not accessible"}), True)
        return ToolOutcome(truncate_json(result.body, limit), False)

    async def _propose_memory(
        self, state: Snapshot, call: dict[str, Any], args: dict[str, Any], limit: int
    ) -> ToolOutcome:
        space_id = _uuid_arg(args, "space_id")
        target = args.get("target_id")
        body = {
            "target_id": str(_uuid_arg(args, "target_id")) if target else None,
            "title": args.get("title") or None,
            "summary": args.get("summary"),
            "markdown": str(args.get("markdown") or ""),
            "reason": str(args.get("reason") or "")[:500],
        }
        await self._started(call, "Предлагает запомнить правило или навык")
        assert state.principal is not None
        result = await self.deps.gateway.request(
            state.principal,
            "POST",
            f"/api/v1/kb/spaces/{space_id}/agent/proposals",
            body=body,
            request_id=self._request_id(state),
        )
        if not result.ok or not isinstance(result.body, dict):
            return ToolOutcome(truncate_json({"error": result.body, "status": result.status}, limit), True)
        proposal = {
            "proposal_id": result.body.get("id"),
            "document_id": result.body.get("document_id"),
            "space_id": str(space_id),
            "status": result.body.get("status"),
            "can_apply": result.body.get("can_apply"),
            "summary": result.body.get("summary"),
        }
        return ToolOutcome(
            json.dumps(proposal, ensure_ascii=False), False, finished={"memory_proposal": proposal}
        )

    async def _started(self, call: dict[str, Any], description: str, **extra: Any) -> None:
        self._action = description
        await self._emit(
            "action_started",
            {"tool_call_id": call["id"], "tool": call["name"], "description": description, **extra},
        )

    def _request_id(self, state: Snapshot) -> str:
        return f"ai-{self.run_id.hex[:16]}-{state.tool_calls_count + 1}"

    async def _call_api(
        self,
        state: Snapshot,
        call: dict[str, Any],
        args: dict[str, Any],
        decision: dict[str, Any] | None,
        prepared: journal.Prepared | None,
        limit: int,
    ) -> ToolOutcome:
        method = str(args.get("method", "")).upper()
        if method not in METHODS:
            raise ToolInputError(f"method must be one of {', '.join(METHODS)}")
        path = normalize_path(str(args.get("path", "")))
        query = args.get("query") or {}
        if not isinstance(query, dict):
            raise ToolInputError("query must be an object")
        body = args.get("body")
        assert state.principal is not None
        request_id = self._request_id(state)
        if prepared is None:
            prepared = await journal.prepare(
                self.deps.gateway, state.principal, method, path, query, body, request_id
            )
        await self._started(
            call,
            prepared.description,
            intent=_intent(args),
            method=method,
            path=path,
            destructive=is_destructive(method, path),
            reversible=prepared.reversible_hint,
        )
        if decision is not None and decision.get("decision") != "approved":
            return _declined(prepared, decision)
        result = await self.deps.gateway.request(
            state.principal, method, path, query=query, body=body, request_id=request_id
        )
        return self._api_outcome(prepared, result, _intent(args), limit, redact=state.tutor)

    def _api_outcome(
        self, prepared: journal.Prepared, result: ApiResult, intent: str | None, limit: int, *, redact: bool
    ) -> ToolOutcome:
        finished: dict[str, Any] = {
            "description": prepared.description,
            "status": result.status,
            "summary": _summary(result),
        }
        action = None
        if prepared.mutating:
            out = journal.outcome(prepared, result)
            finished["reversibility"] = out.reversibility
            action = {
                "method": prepared.method,
                "path": prepared.path,
                "description": prepared.description[:500],
                "intent": intent,
                "request_query": prepared.query,
                "request_body": _storable(prepared.body),
                "response_status": result.status,
                "response_body": _storable(result.body),
                "before": _storable(prepared.before),
                "reversibility": out.reversibility,
                "compensation": out.compensation,
                "note": out.note,
                "entity_type": out.entity_type,
                "entity_id": out.entity_id,
                "parent_type": out.parent_type,
                "parent_id": out.parent_id,
            }
        body = tutor.redact(result.body) if redact else result.body
        text = truncate_json({"status": result.status, "body": body}, limit)
        return ToolOutcome(text, not result.ok, action, finished)

    def _attachment(self, state: Snapshot, raw_id: Any) -> AIAttachment:
        attachment = state.attachments.get(str(raw_id))
        if attachment is None:
            raise ToolInputError("attachment not found in this conversation")
        return attachment

    async def _read_attachment(
        self, state: Snapshot, call: dict[str, Any], args: dict[str, Any]
    ) -> ToolOutcome:
        attachment = self._attachment(state, args.get("attachment_id"))
        await self._started(call, f"Читает вложение «{attachment.filename}»")
        if attachment.kind == AIAttachmentKind.image:
            return ToolOutcome(json.dumps({"error": "this attachment is an image, it has no text"}), True)
        offset = max(0, int(args.get("offset") or 0))
        limit = min(50_000, max(1_000, int(args.get("limit") or 20_000)))
        async with self.deps.sessionmaker() as session:
            text = await session.scalar(
                select(AIAttachment.extracted_text).where(AIAttachment.id == attachment.id)
            )
        text = text or ""
        chunk = text[offset : offset + limit]
        payload = {
            "attachment_id": str(attachment.id),
            "filename": attachment.filename,
            "total_chars": len(text),
            "offset": offset,
            "next_offset": offset + len(chunk) if offset + len(chunk) < len(text) else None,
            "note": attachment.extraction_note,
            "text": chunk,
        }
        return ToolOutcome(json.dumps(payload, ensure_ascii=False), False)

    async def _upload_attachment(
        self,
        state: Snapshot,
        call: dict[str, Any],
        args: dict[str, Any],
        decision: dict[str, Any] | None,
        prepared: journal.Prepared | None,
        limit: int,
    ) -> ToolOutcome:
        attachment = self._attachment(state, args.get("attachment_id"))
        path = normalize_path(str(args.get("path", "")))
        assert state.principal is not None
        request_id = self._request_id(state)
        if prepared is None:
            prepared = await self._prepare(state, call)
        await self._started(
            call,
            prepared.description,
            method="POST",
            path=path,
            destructive=False,
            reversible=prepared.reversible_hint,
        )
        if decision is not None and decision.get("decision") != "approved":
            return _declined(prepared, decision)
        content = await files.load(attachment.storage_key)
        result = await self.deps.gateway.request(
            state.principal,
            "POST",
            path,
            files={"file": (attachment.filename, content, attachment.mime_type)},
            request_id=request_id,
        )
        prepared.body = {"attachment_id": str(attachment.id), "filename": attachment.filename}
        return self._api_outcome(prepared, result, None, limit, redact=state.tutor)

    # ------------------------------------------------------------- prompt assembly

    async def _llm_messages(self, state: Snapshot, model: ModelSpec) -> list[dict[str, Any]]:
        settings = self.settings
        assert state.principal is not None
        listing = "\n".join(
            f"- id={a.id} name={a.filename!r} kind={a.kind} format={a.file_format} size={a.size_bytes}B"
            + (f" note={a.extraction_note!r}" if a.extraction_note else "")
            for a in state.attachments.values()
        )
        system = build_system_prompt(
            user_name=state.user_name,
            user_email=state.principal.email,
            role_code=state.principal.role_code,
            org_name=state.org_name,
            model=model,
            now=utcnow(),
            catalog=self.deps.gateway.catalog_text(),
            attachments=listing,
            permission_mode=state.permission_mode,
            tutor=state.tutor,
            memory=await self._memory_section(state),
        )
        latest_user = next((m for m in reversed(state.messages) if m.role == AIMessageRole.user), None)
        rendered: list[tuple[AIMessage, dict[str, Any], int]] = []
        for message in state.messages:
            if not model.supports_tools and (
                message.role == AIMessageRole.tool or (message.tool_calls and not message.content)
            ):
                continue
            entry, cost = await self._render(message, message is latest_user, state, model)
            if not model.supports_tools:
                entry.pop("tool_calls", None)
            rendered.append((message, entry, cost))

        # Drop whole turns (from one user message to the next) from the beginning until the history fits;
        # the latest user turn is always kept.
        budget = settings.ai_context_max_chars - len(system)
        total = sum(cost for *_, cost in rendered)
        latest_index = next((i for i, (m, *_) in enumerate(rendered) if m is latest_user), len(rendered))
        start = 0
        for turn_start in (i for i, (m, *_) in enumerate(rendered) if m.role == AIMessageRole.user):
            if total <= budget or turn_start > latest_index:
                break
            if turn_start > start:
                total -= sum(cost for *_, cost in rendered[start:turn_start])
                start = turn_start
        out = [{"role": "system", "content": system}]
        if start:
            out.append(
                {"role": "user", "content": "[Earlier part of the conversation was omitted for length.]"}
            )
            out.append({"role": "assistant", "content": "OK."})
        out.extend(entry for _, entry, _ in rendered[start:])
        return out

    async def _memory_section(self, state: Snapshot) -> str:
        """Rules and skills of the user's knowledge bases, with the user's rights.

        Read once per run and again whenever the agent starts working with another knowledge base.
        """
        assert state.principal is not None
        async with self.deps.sessionmaker() as session:
            user = await load_current_user(session, state.principal.organization_id, state.principal.user_id)
            if user is None:
                return ""
            touched = tuple(await rule_context.touched_spaces(session, user, state.messages))
            if self._memory is None or self._memory_key != touched:
                found = await memory.scopes(session, user, state.kb_space_id, touched)
                self._memory = memory.render(found)
                self._memory_key = touched
        return self._memory

    async def _held_for_rules(self, state: Snapshot, call: dict[str, Any]) -> ToolOutcome | None:
        """A changing call into a knowledge base whose rules the model has not seen yet is not executed."""
        assert state.principal is not None
        async with self.deps.sessionmaker() as session:
            user = await load_current_user(session, state.principal.organization_id, state.principal.user_id)
            if user is None:
                return None
            unseen = await rule_context.unseen_rules(session, user, state.kb_space_id, state.messages, call)
        if not unseen:
            return None
        description = "Сначала учитывает правила ИИ пространства"
        await self._started(call, description)
        payload = {
            "status": "not_executed_rules_not_reviewed",
            "detail": "Nothing was changed. These knowledge bases have AI rules you have not seen yet; they are "
            "now in your system prompt. Check them: repeat the call only if the rules allow it, otherwise "
            "do not, and tell the user why.",
            "knowledge_bases": [{"space_id": str(s.space_id), "name": s.label} for s in unseen],
        }
        return ToolOutcome(
            json.dumps(payload, ensure_ascii=False),
            True,
            finished={"description": description, "blocked": True},
        )

    async def _render(
        self, message: AIMessage, is_latest_user: bool, state: Snapshot, model: ModelSpec
    ) -> tuple[dict[str, Any], int]:
        if message.role == AIMessageRole.assistant:
            content = message.content or ""
            if message.kind == "rollback":
                content = f"[System note: the user rolled back actions]\n{content}"
            entry: dict[str, Any] = {"role": "assistant", "content": content}
            if message.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": c["arguments"]},
                    }
                    for c in message.tool_calls
                ]
            return entry, len(content) + len(json.dumps(message.tool_calls))
        if message.role == AIMessageRole.tool:
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "content": message.content or "",
            }, len(message.content or "")

        text_parts = [message.content or ""]
        rich_parts: list[dict[str, Any]] = []
        cost = len(message.content or "")
        for attachment_id in message.attachment_ids or []:
            attachment = state.attachments.get(str(attachment_id))
            if attachment is None:
                continue
            label = f"{attachment.filename} (attachment_id={attachment.id})"
            if attachment.kind == AIAttachmentKind.image:
                if is_latest_user and model.supports_images:
                    content = await files.load(attachment.storage_key)
                    rich_parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": files.data_url(attachment.mime_type, content)},
                        }
                    )
                    text_parts.append(f"[Image attached: {label}]")
                    cost += IMAGE_CONTEXT_COST
                else:
                    text_parts.append(f"[Image attachment: {label}; not shown to you here]")
                continue
            if not is_latest_user:
                text_parts.append(f"[Document attachment: {label}; read it with read_attachment if needed]")
                continue
            if model.document_mode == "native" and attachment.file_format == "pdf" and not masking_enabled():
                content = await files.load(attachment.storage_key)
                rich_parts.append(
                    {
                        "type": "file",
                        "file": {
                            "filename": attachment.filename,
                            "file_data": files.data_url("application/pdf", content),
                        },
                    }
                )
                text_parts.append(f"[PDF attached: {label}]")
                cost += IMAGE_CONTEXT_COST
                continue
            async with self.deps.sessionmaker() as session:
                extracted = await session.scalar(
                    select(AIAttachment.extracted_text).where(AIAttachment.id == attachment.id)
                )
            extracted = extracted or ""
            inline = extracted[: self.settings.ai_inline_document_chars]
            tail = ""
            if len(extracted) > len(inline):
                tail = (
                    f"\n[Truncated: showing {len(inline)} of {len(extracted)} characters. "
                    f"Use read_attachment with offset={len(inline)} for the rest.]"
                )
            note = f"\n[Note: {attachment.extraction_note}]" if attachment.extraction_note else ""
            text_parts.append(
                f'<document name="{attachment.filename}" id="{attachment.id}">\n{inline}{tail}{note}\n</document>'
            )
            cost += len(inline)
        text = "\n\n".join(p for p in text_parts if p)
        if rich_parts:
            return {"role": "user", "content": [{"type": "text", "text": text}, *rich_parts]}, cost
        return {"role": "user", "content": text}, cost


def _safe_args(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _declined(prepared: journal.Prepared, decision: dict[str, Any]) -> ToolOutcome:
    payload = {"status": "declined_by_user", "comment": decision.get("comment")}
    return ToolOutcome(
        json.dumps(payload, ensure_ascii=False),
        True,
        finished={"description": prepared.description, "declined": True},
    )


def _intent(args: dict[str, Any]) -> str | None:
    intent = args.get("intent")
    return str(intent).strip()[:500] or None if intent else None


async def execute_run(deps: AgentDeps, run_id: uuid.UUID) -> None:
    await RunExecutor(deps, run_id).execute()


def _uuid_arg(args: dict[str, Any], name: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(args.get(name)))
    except ValueError:
        raise ToolInputError(f"{name} must be a UUID") from None
