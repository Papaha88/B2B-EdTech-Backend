"""Timing of model calls within one AI request (chat turn or agent run segment)."""

import asyncio
import time

import msgspec

from app.core.errors import AppError
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.llm import Delta, LLMClient, LLMError, LLMResult, OnDelta

CUSTOM_AUTH_CODE = "CUSTOM_ENDPOINT_AUTH_ERROR"


class LLMCallRecord(msgspec.Struct, kw_only=True):
    model: str
    status: str
    error_kind: str | None
    latency_ms: int
    ttft_ms: int | None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0


def _ms(seconds: float) -> int:
    return max(0, round(seconds * 1000))


def call_error_kind(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, LLMError):
        if exc.status_code == 429:
            return "provider_rate_limited"
        if exc.status_code in (401, 403):
            return "provider_auth"
        return "provider_error"
    return "internal"


def request_error_kind(exc: BaseException) -> str:
    if isinstance(exc, AppError):
        if exc.code == CUSTOM_AUTH_CODE:
            return "provider_auth"
        reason = exc.extra.get("reason")
        if isinstance(reason, str):
            return reason
        return "provider_error" if exc.extra.get("provider_type") else "internal"
    return call_error_kind(exc)


class RequestTrace:
    """Collects every model call of one request; times are relative to the request start."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.calls: list[LLMCallRecord] = []
        self._first_output: float | None = None

    def mark_output(self, at: float) -> None:
        if self._first_output is None:
            self._first_output = at

    def elapsed_ms(self) -> int:
        return _ms(time.monotonic() - self.started)

    @property
    def ttft_ms(self) -> int | None:
        return None if self._first_output is None else _ms(self._first_output - self.started)

    @property
    def prompt_tokens(self) -> int:
        return sum(call.prompt_tokens for call in self.calls)

    @property
    def completion_tokens(self) -> int:
        return sum(call.completion_tokens for call in self.calls)

    @property
    def tool_calls(self) -> int:
        return sum(call.tool_calls for call in self.calls)

    def mark_timeout(self) -> None:
        """Calls cut off because the request ran out of time are model timeouts, not user cancellations."""
        for call in self.calls:
            if call.status == "cancelled":
                call.status = "error"
                call.error_kind = "timeout"

    @property
    def last_error_kind(self) -> str | None:
        return self.calls[-1].error_kind if self.calls else None


class TracingLLMClient:
    """`LLMClient` decorator: measures latency and time to the first streamed output of each call."""

    def __init__(self, inner: LLMClient, trace: RequestTrace) -> None:
        self._inner = inner
        self._trace = trace

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        on_delta: OnDelta | None = None,
    ) -> LLMResult:
        started = time.monotonic()
        first: list[float] = []

        async def observe(delta: Delta) -> None:
            if not first:
                first.append(time.monotonic())
                self._trace.mark_output(first[0])
            if on_delta is not None:
                await on_delta(delta)

        try:
            result = await self._inner.complete(model=model, messages=messages, tools=tools, on_delta=observe)
        except asyncio.CancelledError:
            self._record(model, started, first, status="cancelled", error_kind=None)
            raise
        except Exception as exc:
            self._record(model, started, first, status="error", error_kind=call_error_kind(exc))
            raise
        if not first:
            first.append(time.monotonic())
            self._trace.mark_output(first[0])
        self._record(model, started, first, status="ok", error_kind=None, result=result)
        return result

    def _record(
        self,
        model: ModelSpec,
        started: float,
        first: list[float],
        *,
        status: str,
        error_kind: str | None,
        result: LLMResult | None = None,
    ) -> None:
        self._trace.calls.append(
            LLMCallRecord(
                model=model.id,
                status=status,
                error_kind=error_kind,
                latency_ms=_ms(time.monotonic() - started),
                ttft_ms=_ms(first[0] - started) if first else None,
                prompt_tokens=result.prompt_tokens if result else 0,
                completion_tokens=result.completion_tokens if result else 0,
                tool_calls=len(result.tool_calls) if result else 0,
            )
        )
