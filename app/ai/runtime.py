"""Shared plumbing for assistant scenarios: run state, SSE helper, LLM calls."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable

from app.ai.attachments import ProcessedAttachments
from app.ai.scenarios import ScenarioContext
from app.infrastructure.config import Settings


class ScenarioError(Exception):
    """A scenario could not produce a valid answer; the message goes to the client."""


def sse(event: str, data: dict[str, Any]) -> dict[str, str]:
    """Format an SSE event dict for Litestar's ServerSentEvent."""
    return {"event": event, "data": json.dumps(data, default=str)}


@dataclass
class RunState:
    """Mutable bookkeeping of one assistant run (one HTTP request)."""

    organization_id: uuid.UUID
    actor_id: uuid.UUID
    prompt: str
    session_id: uuid.UUID
    client: Any
    settings: Settings
    ctx: ScenarioContext
    attachments: ProcessedAttachments | None = None
    total_tokens: int = 0
    turns: int = 0
    actions_count: int = 0
    # Final assistant text; stored on the session and replayed as history.
    final_summary: str = ""
    # Structured payload for the client (``done.result``).
    result: dict[str, Any] | None = None
    # State saved on the session for the next message of the conversation.
    new_state: dict[str, Any] | None = None
    extras: dict[str, Any] = field(default_factory=dict)


async def stream_reply(
    run: RunState, messages: list[dict[str, Any]]
) -> AsyncGenerator[dict[str, str], None]:
    """Stream one tool-less LLM reply as ``thinking`` events.

    The full text is left in ``run.extras["reply"]`` for the caller.
    """
    parts: list[str] = []
    async for delta_type, value in run.client.chat_stream_tokens(
        messages,
        [],
        max_tokens=run.settings.ai_max_tokens,
        temperature=run.settings.ai_temperature,
        timeout=float(run.settings.ai_request_timeout),
    ):
        if delta_type == "content":
            parts.append(value)
            yield sse("thinking", {"text": value})
        elif delta_type == "done":
            run.total_tokens += value.usage_tokens
            if not parts and value.content:
                parts.append(value.content)
                yield sse("thinking", {"text": value.content})
    run.turns += 1
    run.extras["reply"] = "".join(parts)


async def collect_text(run: RunState, messages: list[dict[str, Any]]) -> str:
    """Run one tool-less LLM call and return the whole reply (nothing is streamed)."""
    parts: list[str] = []
    async for delta_type, value in run.client.chat_stream_tokens(
        messages,
        [],
        max_tokens=run.settings.ai_max_tokens,
        temperature=run.settings.ai_temperature,
        timeout=float(run.settings.ai_request_timeout),
    ):
        if delta_type == "content":
            parts.append(value)
        elif delta_type == "done":
            run.total_tokens += value.usage_tokens
            if not parts and value.content:
                parts.append(value.content)
    run.turns += 1
    return "".join(parts)


def parse_json(text: str) -> Any:
    """Parse a JSON value out of a model reply (tolerates fences and chatter)."""
    s = text.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.DOTALL)
    if fenced:
        s = fenced.group(1)
    try:
        return json.loads(s)
    except ValueError:
        pass
    spans = sorted(
        (s.find(o), o, c) for o, c in (("{", "}"), ("[", "]")) if s.find(o) != -1
    )
    for start, _open, close in spans:
        end = s.rfind(close)
        if end > start:
            try:
                return json.loads(s[start : end + 1])
            except ValueError:
                continue
    raise ValueError("reply is not valid JSON")


async def ask_json(
    run: RunState,
    messages: list[dict[str, Any]],
    validate: Callable[[Any], Any],
    *,
    retries: int = 1,
) -> Any:
    """Ask for JSON, check it with ``validate`` and retry once with the reason.

    ``validate`` returns the cleaned value or raises ``ValueError``.
    """
    messages = list(messages)
    reason = ""
    for _attempt in range(retries + 1):
        text = await collect_text(run, messages)
        try:
            return validate(parse_json(text))
        except ValueError as exc:
            reason = str(exc)
            messages += [
                {"role": "assistant", "content": text},
                {
                    "role": "user",
                    "content": (
                        f"Your previous reply was rejected: {reason}. "
                        "Reply again with ONLY the corrected JSON, no other text."
                    ),
                },
            ]
    raise ScenarioError(f"The model could not produce a valid result ({reason})")


async def stream_reply_gated(
    run: RunState, messages: list[dict[str, Any]]
) -> AsyncGenerator[dict[str, str], None]:
    """Like ``stream_reply``, but a reply that is a control marker is never shown.

    The model answers ``[[NO_ANSWER]]`` / ``[[UNSURE]]`` / ``[[REFUSE:…]]`` instead of
    text when it cannot or may not answer. Those markers are for the server; the first
    characters are held back until it is clear whether the reply is one. Afterwards
    ``run.extras["reply"]`` is the full text and ``run.extras["marker"]`` the marker
    (``None`` for a normal reply).
    """
    from app.ai.guard import split_marker

    parts: list[str] = []
    held = ""
    mode: str | None = None  # None = undecided, "plain" = streaming, "marker" = suppressed

    async for delta_type, value in run.client.chat_stream_tokens(
        messages,
        [],
        max_tokens=run.settings.ai_max_tokens,
        temperature=run.settings.ai_temperature,
        timeout=float(run.settings.ai_request_timeout),
    ):
        if delta_type == "done":
            run.total_tokens += value.usage_tokens
            if not parts and value.content:
                value = value.content
                delta_type = "content"
            else:
                continue
        if delta_type != "content":
            continue
        parts.append(value)
        if mode == "plain":
            yield sse("thinking", {"text": value})
        elif mode is None:
            held += value
            head = held.lstrip()
            if not head:
                continue
            if head.startswith("[["):
                if "]]" in head:
                    mode = "marker"
                elif len(head) > 64:  # not a marker after all
                    mode = "plain"
                    yield sse("thinking", {"text": held})
            elif head == "[":
                continue
            else:
                mode = "plain"
                yield sse("thinking", {"text": held})
    if mode is None and held and split_marker(held)[0] is None:
        yield sse("thinking", {"text": held})
    run.turns += 1
    marker, rest = split_marker("".join(parts))
    run.extras["marker"] = marker
    run.extras["reply"] = rest if marker else "".join(parts)
