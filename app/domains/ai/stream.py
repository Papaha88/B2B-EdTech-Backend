"""Live event stream of an agent run (worker -> API -> browser via SSE).

Events are appended to a per-run Redis Stream, so a client that connects late or reconnects with
`Last-Event-ID` gets the full history. The database stays the source of truth; the stream is best-effort.
"""

import asyncio
import json
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol

from app.config import get_settings

logger = logging.getLogger("app.ai.stream")

TERMINAL_EVENTS = frozenset({"run_completed", "run_failed", "run_cancelled"})
STREAM_TTL_SECONDS = 24 * 3600
STREAM_MAXLEN = 20_000
QUEUE_CHANNEL = "edtech:ai:runs:queued"


@dataclass(frozen=True, slots=True)
class StreamEvent:
    id: str
    event: str
    data: dict[str, Any]


def _dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


class RunEventBus(Protocol):
    async def publish(self, run_id: uuid.UUID, event: str, data: dict[str, Any]) -> str | None: ...

    async def read(self, run_id: uuid.UUID, after: str | None, block_ms: int | None) -> list[StreamEvent]:
        """Events after `after` (None = from the beginning); waits up to `block_ms` when there are none."""
        ...

    async def notify_queued(self) -> None:
        """Wake AI workers: a run was queued (new request, confirmation or answer)."""
        ...

    async def wait_queued(self, max_wait: float) -> bool:
        """Wait up to `max_wait` seconds for a `notify_queued` signal; True when one arrived."""
        ...


class MemoryEventBus:
    """Single-process bus (tests, local runs without Redis)."""

    def __init__(self, max_runs: int = 500) -> None:
        self._events: OrderedDict[uuid.UUID, list[StreamEvent]] = OrderedDict()
        self._max_runs = max_runs
        self._changed: asyncio.Event | None = None
        self._queued: asyncio.Event | None = None

    def _queued_signal(self) -> asyncio.Event:
        if self._queued is None:
            self._queued = asyncio.Event()
        return self._queued

    async def notify_queued(self) -> None:
        self._queued_signal().set()

    async def wait_queued(self, max_wait: float) -> bool:
        signal = self._queued_signal()
        try:
            await asyncio.wait_for(signal.wait(), timeout=max_wait)
        except TimeoutError:
            return False
        signal.clear()
        return True

    def _signal(self) -> asyncio.Event:
        if self._changed is None:
            self._changed = asyncio.Event()
        return self._changed

    async def publish(self, run_id: uuid.UUID, event: str, data: dict[str, Any]) -> str:
        events = self._events.setdefault(run_id, [])
        self._events.move_to_end(run_id)
        while len(self._events) > self._max_runs:
            self._events.popitem(last=False)
        event_id = f"{len(events) + 1}-0"
        events.append(StreamEvent(event_id, event, json.loads(_dumps(data))))
        signal = self._signal()
        signal.set()
        self._changed = asyncio.Event()
        return event_id

    def _after(self, run_id: uuid.UUID, after: str | None) -> list[StreamEvent]:
        events = self._events.get(run_id, [])
        if not after:
            return list(events)
        try:
            index = int(after.split("-", 1)[0])
        except ValueError:
            return list(events)
        return events[index:]

    async def read(self, run_id: uuid.UUID, after: str | None, block_ms: int | None) -> list[StreamEvent]:
        found = self._after(run_id, after)
        if found or not block_ms:
            return found
        signal = self._signal()
        try:
            await asyncio.wait_for(signal.wait(), timeout=block_ms / 1000)
        except TimeoutError:
            return []
        return self._after(run_id, after)


class RedisEventBus:
    def __init__(self, url: str) -> None:
        import redis.asyncio as redis

        self._redis = redis.from_url(url, decode_responses=True)
        self._queue_pubsub: redis.client.PubSub | None = None

    @staticmethod
    def key(run_id: uuid.UUID | str) -> str:
        return f"edtech:ai:run:{run_id}:events"

    @classmethod
    def _erased_key(cls, run_id: uuid.UUID | str) -> str:
        return f"{cls.key(run_id)}:erased"

    async def erase(self, run_id: uuid.UUID | str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.set(self._erased_key(run_id), "1", ex=STREAM_TTL_SECONDS)
            pipe.delete(self.key(run_id))
            await pipe.execute()

    async def close(self) -> None:
        if self._queue_pubsub is not None:
            await self._queue_pubsub.aclose()
        await self._redis.aclose()

    async def notify_queued(self) -> None:
        await self._redis.publish(QUEUE_CHANNEL, "1")

    async def wait_queued(self, max_wait: float) -> bool:
        if self._queue_pubsub is None:
            pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
            await pubsub.subscribe(QUEUE_CHANNEL)
            self._queue_pubsub = pubsub
        try:
            message = await self._queue_pubsub.get_message(ignore_subscribe_messages=True, timeout=max_wait)
        except Exception:
            pubsub, self._queue_pubsub = self._queue_pubsub, None
            await pubsub.aclose()
            raise
        return message is not None

    async def publish(self, run_id: uuid.UUID, event: str, data: dict[str, Any]) -> str | None:
        # Keep the check and write atomic with erase(), including for a running agent.
        event_id = await self._redis.eval(
            """
            if redis.call('EXISTS', KEYS[2]) == 1 then return nil end
            local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*',
                                  'event', ARGV[2], 'data', ARGV[3])
            redis.call('EXPIRE', KEYS[1], ARGV[4])
            return id
            """,
            2,
            self.key(run_id),
            self._erased_key(run_id),
            STREAM_MAXLEN,
            event,
            _dumps(data),
            STREAM_TTL_SECONDS,
        )
        return str(event_id) if event_id is not None else None

    async def read(self, run_id: uuid.UUID, after: str | None, block_ms: int | None) -> list[StreamEvent]:
        response = await self._redis.xread(
            {self.key(run_id): after or "0-0"}, count=500, block=block_ms or None
        )
        events: list[StreamEvent] = []
        for _key, entries in response or []:
            for entry_id, fields in entries:
                try:
                    events.append(StreamEvent(str(entry_id), fields["event"], json.loads(fields["data"])))
                except KeyError, ValueError:
                    continue
        return events


_bus: RunEventBus | None = None
_bus_url: str | None = None


def get_event_bus() -> RunEventBus:
    global _bus, _bus_url
    url = get_settings().redis_url
    if _bus is None or _bus_url != url:
        _bus = RedisEventBus(url) if url else MemoryEventBus()
        _bus_url = url
    return _bus


async def notify_queued_safely(bus: RunEventBus) -> None:
    """A lost wake-up only delays the run until the worker's next poll."""
    try:
        await bus.notify_queued()
    except Exception as exc:
        logger.warning("failed to wake AI workers: %s", exc)


async def publish_safely(bus: RunEventBus, run_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
    """Streaming must never break a run: failures are logged and the client falls back to polling."""
    try:
        await bus.publish(run_id, event, data)
    except Exception as exc:
        logger.warning("failed to publish %s for run %s: %s", event, run_id, exc)
