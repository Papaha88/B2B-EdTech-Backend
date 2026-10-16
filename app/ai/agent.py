"""Streaming AI agent: multi-turn tool-calling loop yielding SSE events.

The agent is an async generator that yields ``{"event": ..., "data": ...}``
dicts. Each tool execution creates its own DB session (independent of any
request lifecycle) so actions commit atomically even if the SSE stream is
interrupted.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, AsyncGenerator

from app.ai.client import AIClient
from app.ai.service import complete_ai_session, create_ai_session, log_ai_action, resolve_model
from app.ai.tools import TOOL_DEFINITIONS, execute_tool
from app.infrastructure.config import get_settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are an AI assistant for a B2B corporate learning platform (LMS). You help \
administrators create educational content and assign it to employees.

## Your capabilities
You can create courses, lessons, content blocks, publish lessons, and assign \
them to employees or departments. You operate within a single organization \
and cannot access other organizations' data.

## Workflow
1. If you need department or employee IDs, call list_departments or list_employees first.
2. Create a lesson (optionally inside a course) with create_lesson.
3. Add content blocks in order: text, questions, definitions, video links.
4. Publish the lesson with publish_lesson.
5. Assign the published lesson to employees or departments with assign_lesson.

## Block types
- **text**: HTML/markdown content (allowed: p, br, strong, em, ul, ol, li, h1-h4, blockquote, code, pre, a).
- **single_choice**: One correct answer from 2-10 options.
- **multiple_choice**: Multiple correct answers from 2-10 options.
- **matching**: Match left items to right items (one-to-one).
- **definition**: A term and its definition.
- **video_link**: HTTPS URL from youtube.com, youtu.be, vimeo.com, or rutube.ru.
- Image blocks are NOT supported — use text or definition blocks instead.

## Rules
- Always create the lesson first, then add blocks, then publish, then assign.
- A lesson must have at least one block before publishing.
- Only published lessons can be assigned.
- When assigning to a department, all active employees in the subtree are assigned.
- Provide clear, educational content. Questions should be unambiguous.
- After completing all actions, summarize what you did.
"""


def _sse(event: str, data: dict[str, Any]) -> dict[str, str]:
    """Format an SSE event dict for Litestar's ServerSentEvent."""
    return {"event": event, "data": json.dumps(data, default=str)}


async def run_agent_streaming(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    prompt: str,
) -> AsyncGenerator[dict[str, str], None]:
    """Run the AI agent and yield SSE events.

    The generator manages its own DB sessions (via the session factory) — \
    it does NOT rely on any request-scoped session.
    """
    settings = get_settings()

    if not settings.ai_api_key.get_secret_value():
        yield _sse("error", {"message": "AI is not configured (AI_API_KEY is empty)"})
        return

    # Resolve the model from the organization's plan (fallback to global default).
    model = await resolve_model(organization_id=organization_id)

    # Create the AI session record.
    ai_session = await create_ai_session(
        organization_id=organization_id,
        actor_id=actor_id,
        prompt=prompt,
        model=model,
    )
    session_id = ai_session["id"]
    yield _sse("session_started", {"session_id": session_id, "model": model})

    client = AIClient(
        api_key=settings.ai_api_key.get_secret_value(),
        base_url=settings.ai_base_url,
        model=model,
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]

    total_tokens = 0
    turns = 0
    actions_count = 0
    final_summary = ""
    error_message = None

    try:
        for turn in range(settings.ai_max_turns):
            turns = turn + 1

            # Stream the LLM response token-by-token.
            content_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []

            async for delta_type, value in client.chat_stream_tokens(
                messages,
                TOOL_DEFINITIONS,
                max_tokens=settings.ai_max_tokens,
                temperature=settings.ai_temperature,
                timeout=float(settings.ai_request_timeout),
            ):
                if delta_type == "content":
                    content_parts.append(value)
                    yield _sse("thinking", {"text": value})
                elif delta_type == "done":
                    tool_calls = value.tool_calls
                    total_tokens += value.usage_tokens
                    # Content was already accumulated from "content" events.
                    # Fallback: some providers send content only in the final chunk.
                    if not content_parts and value.content:
                        content_parts.append(value.content)

            assistant_content = "".join(content_parts)
            if assistant_content:
                final_summary = assistant_content

            # Append the assistant message (with tool_calls if any).
            assistant_msg: dict[str, Any] = {"role": "assistant", "content": assistant_content or None}
            if tool_calls:
                assistant_msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], default=str)}}
                    for tc in tool_calls
                ]
            messages.append(assistant_msg)

            if not tool_calls:
                # No more tool calls — the assistant is done.
                break

            # Execute each tool call.
            for tc in tool_calls:
                tool_name = tc["name"]
                tool_args = tc["arguments"]

                yield _sse("tool_call", {"tool": tool_name, "arguments": tool_args})

                result = await execute_tool(
                    tool_name, tool_args,
                    organization_id=organization_id, actor_id=actor_id,
                )

                yield _sse("tool_result", {"tool": tool_name, "result": result})
                actions_count += 1

                # Log the action.
                await log_ai_action(
                    session_id=uuid.UUID(session_id),
                    organization_id=organization_id,
                    turn=turns,
                    tool_name=tool_name,
                    arguments=tool_args,
                    result=result,
                    error=result.get("error"),
                )

                # Feed the tool result back to the LLM.
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, default=str),
                })
        else:
            # Loop exhausted without a final response.
            error_message = f"Max turns ({settings.ai_max_turns}) exceeded"
            yield _sse("error", {"message": error_message})

    except Exception as exc:
        logger.exception("AI agent session %s failed", session_id)
        error_message = str(exc)[:500]
        yield _sse("error", {"message": error_message})

    # Update the session record.
    status = "failed" if error_message else "completed"
    await complete_ai_session(
        session_id=uuid.UUID(session_id),
        status=status,
        summary=final_summary if not error_message else None,
        error=error_message,
        total_tokens=total_tokens,
        turns=turns,
        actions_count=actions_count,
    )

    if not error_message:
        yield _sse("done", {
            "session_id": session_id,
            "summary": final_summary,
            "actions_count": actions_count,
            "total_tokens": total_tokens,
            "turns": turns,
        })
