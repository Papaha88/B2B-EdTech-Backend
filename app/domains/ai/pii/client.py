"""`LLMClient` decorator: the provider sees labels, everything inside the platform sees real values.

The payload is masked right before it leaves; the reply (text, reasoning, tool-call arguments, streamed
deltas) is unmasked before any caller sees it. So tool calls run on real values, messages are stored and
shown with real values, and no other code needs to know about masking.
"""

import dataclasses

from app.domains.ai.catalog import ModelSpec
from app.domains.ai.llm import Delta, LLMClient, LLMResult, OnDelta, ToolCall
from app.domains.ai.pii.guard import masking_enabled, opened
from app.domains.ai.pii.masker import PiiMasker
from app.domains.ai.pii.session import PiiSession
from app.domains.ai.pii.stream import StreamUnmasker
from app.domains.ai.pii.types import Message


class _DeltaUnmasker:
    def __init__(self, masker: PiiMasker, sink: OnDelta) -> None:
        self._masker = masker
        self._sink = sink
        self._streams: dict[tuple[str, int], tuple[Delta, StreamUnmasker]] = {}

    async def __call__(self, delta: Delta) -> None:
        if delta.kind == "tool_call":
            await self._sink(delta)
            return
        key = (delta.kind, delta.index)
        if key not in self._streams:
            unmask = (
                self._masker.unmask_json_text if delta.kind == "tool_arguments" else self._masker.unmask_text
            )
            self._streams[key] = (delta, StreamUnmasker(unmask))
        else:
            self._streams[key] = (delta, self._streams[key][1])
        text = self._streams[key][1].feed(delta.text)
        if text:
            await self._sink(dataclasses.replace(delta, text=text))

    async def flush(self) -> None:
        for last, stream in self._streams.values():
            text = stream.flush()
            if text:
                await self._sink(dataclasses.replace(last, text=text))
        self._streams.clear()


class MaskingLLMClient:
    def __init__(self, inner: LLMClient, session: PiiSession) -> None:
        self._inner = inner
        self.session = session

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[Message],
        tools: list[Message],
        on_delta: OnDelta | None = None,
    ) -> LLMResult:
        if not masking_enabled():
            return await self._inner.complete(model=model, messages=messages, tools=tools, on_delta=on_delta)
        masked = await self.session.mask(messages)
        masker = self.session.masker
        forward = _DeltaUnmasker(masker, on_delta) if on_delta is not None else None
        with opened():
            result = await self._inner.complete(model=model, messages=masked, tools=tools, on_delta=forward)
        if forward is not None:
            await forward.flush()
        return LLMResult(
            content=masker.unmask_text(result.content) if result.content is not None else None,
            tool_calls=[
                ToolCall(id=call.id, name=call.name, arguments=masker.unmask_json_text(call.arguments))
                for call in result.tool_calls
            ],
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
        )
