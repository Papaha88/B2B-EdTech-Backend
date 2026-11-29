"""Rollback of agent actions: compensating API calls in reverse order, made as the user who ran the agent."""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit import record_action
from app.core.errors import ConflictError, field_error
from app.core.events import emit_event
from app.db.base import AI_ACTIVE_RUN_STATUSES, AIMessageRole, utcnow
from app.db.models import AIAction, AIMessage, AIRun
from app.domains.ai.runtime import add_message
from app.domains.ai.tools import API_PREFIX, ApiGateway, Principal

SUCCESS_STATUSES = {"rolled_back", "covered", "nothing_to_do"}
STATUS_LABELS = {
    "rolled_back": "отменено",
    "covered": "отменено вместе с родительской сущностью",
    "nothing_to_do": "откатывать нечего",
    "not_reversible": "нельзя откатить",
    "failed": "откат не удался",
}


@dataclass(slots=True)
class RollbackReport:
    items: list[dict[str, Any]] = field(default_factory=list)
    message: AIMessage | None = None

    def count(self, status: str) -> int:
        return sum(1 for i in self.items if i["status"] == status)


class Rollback:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        gateway: ApiGateway,
        principal: Principal,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.gateway = gateway
        self.principal = principal
        self.report = RollbackReport()

    async def _apply(self, action: AIAction) -> tuple[bool, str | None]:
        for index, step in enumerate(action.compensation or []):
            path = step["path"] if step["path"].startswith(API_PREFIX) else API_PREFIX + step["path"]
            result = await self.gateway.request(
                self.principal,
                step["method"],
                path,
                query=step.get("query") or {},
                body=step.get("body"),
                request_id=f"ai-rb-{action.id.hex[:16]}-{index}",
            )
            if result.ok or (result.status == 404 and step["method"] == "DELETE" and action.entity_type):
                continue  # deleting something that is already gone is fine
            detail = result.body.get("detail") if isinstance(result.body, dict) else result.body
            codes = (
                [e.get("code") for e in result.body.get("errors") or [] if isinstance(e, dict)]
                if isinstance(result.body, dict)
                else []
            )
            suffix = f" ({', '.join(map(str, codes))})" if codes else ""
            return False, f"{step['method']} {path}: HTTP {result.status} {detail}{suffix}"[:2000]
        return True, None

    async def _mark(self, action: AIAction, status: str, error: str | None = None) -> None:
        async with self.sessionmaker() as session, session.begin():
            row = await session.get(AIAction, action.id, with_for_update=True)
            if row is None:
                return
            row.rollback_status = status
            row.rollback_error = error
            if status in {"rolled_back", "covered"}:
                row.rolled_back_at = utcnow()
        self.report.items.append(
            {"action_id": action.id, "description": action.description, "status": status, "error": error}
        )

    async def _process(self, action: AIAction) -> None:
        if action.reversibility == "noop":
            await self._mark(action, "nothing_to_do")
        elif action.reversibility != "reversible":
            await self._mark(action, "not_reversible", action.note)
        else:
            ok, error = await self._apply(action)
            await self._mark(action, "rolled_back" if ok else "failed", error)

    async def run(self, actions: list[AIAction]) -> RollbackReport:
        ordered = sorted(actions, key=lambda a: (a.created_at, a.id), reverse=True)
        created = {
            (a.entity_type, a.entity_id)
            for a in ordered
            if a.entity_type and a.entity_id and a.reversibility == "reversible"
        }
        deferred: dict[tuple[str, str], list[AIAction]] = defaultdict(list)
        for action in ordered:
            parent = (action.parent_type, action.parent_id)
            if action.parent_type and parent in created and not action.entity_type:
                deferred[parent].append(action)  # undone by deleting the parent created in the same batch
                continue
            key = (action.entity_type, action.entity_id)
            if action.entity_type and key in created:
                ok, error = await self._apply(action)
                await self._mark(action, "rolled_back" if ok else "failed", error)
                for child in deferred.pop(key, []):  # type: ignore[arg-type]
                    if ok:
                        await self._mark(child, "covered")
                    else:
                        await self._process(child)
                continue
            await self._process(action)
        for children in deferred.values():
            for child in children:
                await self._process(child)
        return self.report


def summary_text(report: RollbackReport, scope: str) -> str:
    lines = [
        f"↩️ Откат {scope}: отменено {report.count('rolled_back') + report.count('covered')}, "
        f"не удалось {report.count('failed')}, нельзя откатить {report.count('not_reversible')}."
    ]
    for item in report.items:
        mark = "✓" if item["status"] in SUCCESS_STATUSES else "✗"
        line = f"{mark} {item['description']} — {STATUS_LABELS.get(item['status'], item['status'])}"
        if item["error"] and item["status"] != "nothing_to_do":
            line += f" ({item['error']})"
        lines.append(line)
    return "\n".join(lines)


async def lock_conversation(session: AsyncSession, conversation_id: uuid.UUID) -> None:
    locked = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"ai-rollback:{conversation_id}"},
    )
    if not locked:
        raise ConflictError(
            "A rollback is already in progress", errors=[field_error(None, "ROLLBACK_IN_PROGRESS")]
        )
    active = await session.scalar(
        select(AIRun.id).where(
            AIRun.conversation_id == conversation_id, AIRun.status.in_(AI_ACTIVE_RUN_STATUSES)
        )
    )
    if active is not None:
        raise ConflictError(
            "Wait until the agent finishes (or cancel the run) before rolling back",
            errors=[field_error(None, "RUN_IN_PROGRESS")],
        )


async def finish(
    session: AsyncSession,
    report: RollbackReport,
    *,
    conversation_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    scope: str,
    target_type: str,
    target_id: uuid.UUID,
) -> None:
    """Record the outcome: run statuses, a rollback note in the conversation, audit and an event."""
    run_ids = {item_run for item_run in await _runs_of(session, [i["action_id"] for i in report.items])}
    for run_id in run_ids:
        statuses = list(
            await session.scalars(select(AIAction.rollback_status).where(AIAction.run_id == run_id))
        )
        run = await session.get(AIRun, run_id)
        if run is None:
            continue
        undone = [s for s in statuses if s != "none"]
        if undone and all(s in SUCCESS_STATUSES for s in statuses):
            run.rollback_status = "rolled_back"
        elif any(s in {"rolled_back", "covered"} for s in statuses):
            run.rollback_status = "partial"
        run.rolled_back_at = utcnow()
    if report.items:
        report.message = await add_message(
            session,
            conversation_id,
            role=AIMessageRole.assistant,
            kind="rollback",
            content=summary_text(report, scope),
        )
    metadata = {
        "rolled_back": report.count("rolled_back"),
        "covered": report.count("covered"),
        "failed": report.count("failed"),
        "not_reversible": report.count("not_reversible"),
    }
    record_action(
        session,
        organization_id=organization_id,
        actor_id=user_id,
        action="ai.rollback",
        target_type=target_type,
        target_id=target_id,
        metadata=metadata,
    )
    emit_event(
        session,
        "ai.rollback_performed",
        aggregate_type=target_type,
        aggregate_id=target_id,
        actor_id=user_id,
        organization_id=organization_id,
        payload={"conversation_id": conversation_id, **metadata},
    )


async def _runs_of(session: AsyncSession, action_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    if not action_ids:
        return []
    return list(await session.scalars(select(AIAction.run_id).where(AIAction.id.in_(action_ids)).distinct()))
