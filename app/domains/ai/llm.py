"""OpenAI-compatible chat-completions client with tool calling and token streaming."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx
import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionChunk

from app.config import Settings
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.pii.guard import require_masked


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(slots=True)
class LLMResult:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Delta:
    """A streamed piece of the model output."""

    kind: Literal["text", "reasoning", "tool_call", "tool_arguments"]
    text: str = ""
    index: int = 0
    tool_call_id: str | None = None
    name: str | None = None


OnDelta = Callable[[Delta], Awaitable[None]]


class LLMError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class LLMEmptyResponseError(LLMError):
    def __init__(self) -> None:
        super().__init__("AI provider returned an empty response")


class LLMTimeoutError(LLMError):
    """The provider stayed silent: no first chunk (`first_token`) or a too long pause mid-response (`idle`)."""

    def __init__(self, phase: Literal["first_token", "idle"], seconds: float) -> None:
        self.phase = phase
        self.seconds = seconds
        super().__init__(f"AI provider sent nothing for {seconds:g}s ({phase})")


class LLMClient(Protocol):
    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: OnDelta | None = None,
    ) -> LLMResult: ...


class OpenAICompatibleClient:
    def __init__(
        self,
        settings: Settings,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        follow_redirects: bool = True,
        max_retries: int = 2,
        first_token_timeout: float | None = None,
        idle_timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._first_token_timeout = first_token_timeout
        self._request_timeout = settings.ai_request_timeout_seconds
        self._idle_timeout = idle_timeout
        self._client = AsyncOpenAI(
            api_key=api_key or settings.ai_api_key or "not-configured",
            base_url=base_url or settings.ai_base_url,
            timeout=settings.ai_request_timeout_seconds,
            max_retries=max_retries,
            http_client=httpx.AsyncClient(
                follow_redirects=follow_redirects,
                timeout=settings.ai_request_timeout_seconds,
                transport=transport,
                trust_env=transport is None,
            ),
        )

    async def aclose(self) -> None:
        await self._client.close()

    @staticmethod
    def _kwargs(model: ModelSpec) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if model.temperature is not None:
            kwargs["temperature"] = model.temperature
        if model.max_output_tokens:
            kwargs["max_completion_tokens"] = model.max_output_tokens
        if model.extra_body:
            kwargs["extra_body"] = dict(model.extra_body)
        return kwargs

    @staticmethod
    def _tool_kwargs(tools: list[dict[str, Any]]) -> dict[str, Any]:
        """Plain chat (no tools) must not send an empty `tools` array: providers reject it."""
        return {"tools": tools, "tool_choice": "auto"} if tools else {}

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: OnDelta | None = None,
    ) -> LLMResult:
        require_masked()
        try:
            if model.stream:
                return await self._stream(model, messages, tools, on_delta)
            return await self._single(model, messages, tools, on_delta)
        except openai.APITimeoutError as exc:
            raise LLMTimeoutError("first_token", self._request_timeout) from exc
        except openai.APIStatusError as exc:
            raise LLMError(
                f"AI provider returned HTTP {exc.status_code}: {str(exc.message)[:500]}",
                status_code=exc.status_code,
            ) from exc
        except openai.APIError as exc:
            raise LLMError(f"AI provider error: {str(exc)[:500]}") from exc

    async def _single(
        self,
        model: ModelSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: OnDelta | None,
    ) -> LLMResult:
        response = await self._client.chat.completions.create(
            model=model.id,
            messages=messages,  # type: ignore[arg-type]
            **self._tool_kwargs(tools),
            **self._kwargs(model),
        )
        if not response.choices:
            raise LLMError("AI provider returned no choices")
        message = response.choices[0].message
        calls = [
            ToolCall(
                id=tc.id or f"call_{uuid.uuid4().hex[:24]}",
                name=tc.function.name,
                arguments=tc.function.arguments or "{}",
            )
            for tc in (message.tool_calls or [])
            if getattr(tc, "function", None) is not None
        ]
        if on_delta is not None:
            if message.content:
                await on_delta(Delta("text", message.content))
            for index, call in enumerate(calls):
                await on_delta(Delta("tool_call", index=index, tool_call_id=call.id, name=call.name))
                await on_delta(Delta("tool_arguments", call.arguments, index=index, tool_call_id=call.id))
        usage = response.usage
        return LLMResult(
            content=message.content,
            tool_calls=calls,
            prompt_tokens=(usage.prompt_tokens or 0) if usage else 0,
            completion_tokens=(usage.completion_tokens or 0) if usage else 0,
        )

    async def _stream(
        self,
        model: ModelSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: OnDelta | None,
    ) -> LLMResult:
        kwargs = self._kwargs(model)
        if model.stream_usage:
            kwargs["stream_options"] = {"include_usage": True}
        text: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        prompt_tokens = completion_tokens = 0
        loop = asyncio.get_running_loop()
        phase: Literal["first_token", "idle"] = "first_token"
        try:
            async with asyncio.timeout_at(self._deadline(loop, self._first_token_timeout)) as deadline:
                stream = await self._client.chat.completions.create(
                    model=model.id,
                    messages=messages,  # type: ignore[arg-type]
                    **self._tool_kwargs(tools),
                    stream=True,
                    **kwargs,
                )
                async for chunk in stream:
                    phase = "idle"
                    deadline.reschedule(self._deadline(loop, self._idle_timeout))
                    prompt_tokens, completion_tokens = await self._consume_chunk(
                        chunk, text, calls, on_delta, prompt_tokens, completion_tokens
                    )
        except TimeoutError as exc:
            seconds = self._first_token_timeout if phase == "first_token" else self._idle_timeout
            raise LLMTimeoutError(phase, seconds or self._request_timeout) from exc
        tool_calls = [
            ToolCall(
                id=slot["id"] or f"call_{uuid.uuid4().hex[:24]}",
                name=slot["name"],
                arguments=slot["arguments"] or "{}",
            )
            for _, slot in sorted(calls.items())
            if slot["name"]
        ]
        content = "".join(text) or None
        if content is None and not tool_calls:
            raise LLMEmptyResponseError()
        return LLMResult(content, tool_calls, prompt_tokens, completion_tokens)

    @staticmethod
    def _deadline(loop: asyncio.AbstractEventLoop, seconds: float | None) -> float | None:
        return loop.time() + seconds if seconds else None

    @staticmethod
    async def _consume_chunk(
        chunk: ChatCompletionChunk,
        text: list[str],
        calls: dict[int, dict[str, Any]],
        on_delta: OnDelta | None,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> tuple[int, int]:
        if chunk.usage:
            prompt_tokens = chunk.usage.prompt_tokens or prompt_tokens
            completion_tokens = chunk.usage.completion_tokens or completion_tokens
        for choice in chunk.choices:
            delta = choice.delta
            if delta is None:
                continue
            reasoning = (getattr(delta, "model_extra", None) or {}).get("reasoning_content")
            if reasoning and on_delta is not None:
                await on_delta(Delta("reasoning", str(reasoning)))
            if delta.content:
                text.append(delta.content)
                if on_delta is not None:
                    await on_delta(Delta("text", delta.content))
            for tc in delta.tool_calls or []:
                slot = calls.setdefault(
                    tc.index, {"id": None, "name": "", "arguments": "", "announced": False}
                )
                if tc.id:
                    slot["id"] = tc.id
                if tc.function is not None:
                    if tc.function.name:
                        slot["name"] += tc.function.name
                    if slot["name"] and not slot["announced"]:
                        slot["id"] = slot["id"] or f"call_{uuid.uuid4().hex[:24]}"
                        slot["announced"] = True
                        if on_delta is not None:
                            await on_delta(
                                Delta(
                                    "tool_call",
                                    index=tc.index,
                                    tool_call_id=slot["id"],
                                    name=slot["name"],
                                )
                            )
                    if tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
                        if on_delta is not None:
                            await on_delta(
                                Delta(
                                    "tool_arguments",
                                    tc.function.arguments,
                                    index=tc.index,
                                    tool_call_id=slot["id"],
                                )
                            )
        return prompt_tokens, completion_tokens
