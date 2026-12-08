"""Rules of the knowledge bases the agent works with reach the model before it acts there.

Spaces the agent has referenced in a conversation (see `rule_targets`) join the rules of the system prompt from
the next model request on, in this and every later run of the conversation. A changing call into a space whose
rules the model has not had in its context yet is held back once, so the model decides with the rules in view.
"""

import uuid
from collections.abc import Iterable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.db.base import AIMessageRole
from app.db.models import AIMessage
from app.domains.ai import memory, rule_targets


def _calls(messages: Iterable[AIMessage]) -> list[Mapping[str, object]]:
    return [
        call
        for message in messages
        if message.role == AIMessageRole.assistant and message.tool_calls
        for call in message.tool_calls
    ]


def _before_latest_assistant(messages: Sequence[AIMessage]) -> list[AIMessage]:
    """The history the model had when it wrote its latest tool calls."""
    latest = next(
        (i for i in range(len(messages) - 1, -1, -1) if messages[i].role == AIMessageRole.assistant), None
    )
    return list(messages if latest is None else messages[:latest])


async def touched_spaces(
    session: AsyncSession, user: CurrentUser, messages: Iterable[AIMessage]
) -> list[uuid.UUID]:
    return await memory.resolve_spaces(session, user, rule_targets.of_calls(_calls(messages)))


async def unseen_rules(
    session: AsyncSession,
    user: CurrentUser,
    context_space: uuid.UUID | None,
    messages: Sequence[AIMessage],
    call: Mapping[str, object],
) -> list[memory.Scope]:
    """Rules of the spaces a changing call targets that were not in the model's context when it made the call."""
    if not rule_targets.is_changing(call):
        return []
    target = await memory.resolve_spaces(session, user, rule_targets.of_call(call))
    if not target:
        return []
    seen = await touched_spaces(session, user, _before_latest_assistant(messages))
    candidates = [space for space in target if space not in seen]
    if not candidates:
        return []
    in_context = {s.space_id for s in await memory.scopes(session, user, context_space, seen) if s.rules}
    candidates = [space for space in candidates if space not in in_context]
    if not candidates:
        return []
    return [
        scope
        for scope in await memory.scopes(session, user, None, candidates)
        if scope.space_id in candidates and scope.rules
    ]
