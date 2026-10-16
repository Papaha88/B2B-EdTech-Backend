"""Async OpenAI-compatible LLM client (A6API gateway).

Wraps ``openai.AsyncOpenAI`` and exposes a single streaming method that
yields content tokens and accumulates tool-call fragments so the agent
loop can react to them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


@dataclass
class ToolCallAccumulator:
    """Accumulates tool-call fragments across streaming chunks."""

    id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class StreamResult:
    """Final result after a streaming LLM response completes."""

    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage_tokens: int = 0


class AIClient:
    """Thin wrapper over ``AsyncOpenAI`` for chat completions with tools."""

    def __init__(self, api_key: str, base_url: str, model: str) -> None:
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 4096,
        temperature: float = 0.4,
        timeout: float = 120.0,
    ) -> tuple[str, list[dict[str, Any]], int]:
        """Stream a chat completion and return ``(content, tool_calls, tokens)``.

        ``content`` is the concatenated text delta. ``tool_calls`` is a list
        of ``{id, name, arguments}`` dicts with parsed JSON arguments.
        ``tokens`` is the total token usage (0 if not reported).
        """
        accumulators: dict[int, ToolCallAccumulator] = {}
        content_parts: list[str] = []
        total_tokens = 0

        kwargs: dict[str, Any] = dict(
            model=self._model,
            messages=messages,
            stream=True,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
        )
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        stream = await self._client.chat.completions.create(**kwargs)

        async for chunk in stream:
            if not chunk.choices:
                # Some providers send a final chunk with usage only.
                if hasattr(chunk, "usage") and chunk.usage:
                    total_tokens = chunk.usage.total_tokens or 0
                continue

            delta = chunk.choices[0].delta

            if delta and delta.content:
                content_parts.append(delta.content)

            if delta and delta.tool_calls:
                for tc_fragment in delta.tool_calls:
                    idx = tc_fragment.index
                    acc = accumulators.setdefault(idx, ToolCallAccumulator())
                    if tc_fragment.id:
                        acc.id = tc_fragment.id
                    if tc_fragment.function and tc_fragment.function.name:
                        acc.name = tc_fragment.function.name
                    if tc_fragment.function and tc_fragment.function.arguments:
                        acc.arguments += tc_fragment.function.arguments

            if chunk.choices[0].finish_reason and chunk.choices[0].finish_reason != "tool_calls":
                if hasattr(chunk, "usage") and chunk.usage:
                    total_tokens = chunk.usage.total_tokens or 0

        content = "".join(content_parts)

        tool_calls: list[dict[str, Any]] = []
        for idx in sorted(accumulators):
            acc = accumulators[idx]
            try:
                parsed_args = json.loads(acc.arguments) if acc.arguments else {}
            except json.JSONDecodeError:
                logger.warning("LLM returned malformed tool arguments: %s", acc.arguments[:200])
                parsed_args = {}
            tool_calls.append({
                "id": acc.id,
                "name": acc.name,
                "arguments": parsed_args,
            })

        return content, tool_calls, total_tokens

    async def chat_stream_tokens(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 4096,
        temperature: float = 0.4,
        timeout: float = 120.0,
    ):
        """Yield ``(delta_type, value)`` tuples as the stream progresses.

        ``delta_type`` is ``"content"`` (value=str token) or ``"done"``
        (value=StreamResult with accumulated content and tool_calls).
        Tool-call fragments are accumulated silently and returned in the
        ``"done"`` event.
        """
        accumulators: dict[int, ToolCallAccumulator] = {}
        content_parts: list[str] = []
        total_tokens = 0

        kwargs: dict[str, Any] = dict(
            model=self._model,
            messages=messages,
            stream=True,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
        )
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        stream = await self._client.chat.completions.create(**kwargs)

        async for chunk in stream:
            if not chunk.choices:
                if hasattr(chunk, "usage") and chunk.usage:
                    total_tokens = chunk.usage.total_tokens or 0
                continue

            delta = chunk.choices[0].delta

            if delta and delta.content:
                content_parts.append(delta.content)
                yield "content", delta.content

            if delta and delta.tool_calls:
                for tc_fragment in delta.tool_calls:
                    idx = tc_fragment.index
                    acc = accumulators.setdefault(idx, ToolCallAccumulator())
                    if tc_fragment.id:
                        acc.id = tc_fragment.id
                    if tc_fragment.function and tc_fragment.function.name:
                        acc.name = tc_fragment.function.name
                    if tc_fragment.function and tc_fragment.function.arguments:
                        acc.arguments += tc_fragment.function.arguments

            finish = chunk.choices[0].finish_reason
            if finish:
                if hasattr(chunk, "usage") and chunk.usage:
                    total_tokens = chunk.usage.total_tokens or 0

        # Build final tool calls
        tool_calls: list[dict[str, Any]] = []
        for idx in sorted(accumulators):
            acc = accumulators[idx]
            try:
                parsed_args = json.loads(acc.arguments) if acc.arguments else {}
            except json.JSONDecodeError:
                parsed_args = {}
            tool_calls.append({"id": acc.id, "name": acc.name, "arguments": parsed_args})

        yield "done", StreamResult(
            content="".join(content_parts),
            tool_calls=tool_calls,
            usage_tokens=total_tokens,
        )
