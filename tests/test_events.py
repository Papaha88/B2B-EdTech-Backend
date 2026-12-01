"""Guarantees of the event-driven pipeline (outbox, publisher ordering, consumer at-least-once)."""

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import update

from app.config import get_settings
from app.core.events import emit_event
from app.db.base import OutboxStatus
from app.db.models import OutboxEvent
from app.db.session import get_sessionmaker
from app.workers.loops import cleanup_outbox, consume_batch, publish_outbox_batch
from tests.conftest import events, register


async def test_events_are_written_only_with_committed_changes(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    await org.department("Sales")
    before = len(await events())
    dup = await client.post("/api/v1/departments", json={"name": "sales"}, headers=org.h)
    assert dup.status_code == 409
    assert len(await events()) == before  # rolled back together with the business change

    await org.department("HR")
    created = await events("department.created")
    assert len(created) == 2
    audit = [e for e in await events("audit.action_recorded") if e.payload["action"] == "department.created"]
    assert len(audit) == 2


async def test_unknown_event_type_is_rejected() -> None:
    async with get_sessionmaker()() as session:
        with pytest.raises(ValueError, match="Unknown event type"):
            emit_event(session, "made.up", aggregate_type="x", aggregate_id=uuid.uuid4())


async def test_publisher_stops_at_first_failure_to_keep_order(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    await org.department("A")
    await org.department("B")
    pending = await events()
    assert len(pending) >= 3
    sent: list[dict[str, Any]] = []

    async def flaky(topic: str, *, value: bytes, key: bytes) -> None:
        if len(sent) == 1:
            raise RuntimeError("broker unavailable")
        sent.append(json.loads(value))

    settings = get_settings()
    assert await publish_outbox_batch(get_sessionmaker(), settings, flaky) == 1
    after = {e.event_id: e for e in await events()}
    first, second = pending[0], pending[1]
    assert after[first.event_id].status == OutboxStatus.published
    assert after[second.event_id].status == OutboxStatus.pending and after[second.event_id].attempts == 1
    assert all(after[e.event_id].status == OutboxStatus.pending for e in pending[2:])
    assert all(after[e.event_id].attempts == 0 for e in pending[2:])

    async def ok(topic: str, *, value: bytes, key: bytes) -> None:
        sent.append(json.loads(value))

    assert await publish_outbox_batch(get_sessionmaker(), settings, ok) == len(pending) - 1
    assert [e["event_id"] for e in sent] == [str(e.event_id) for e in pending]  # original order kept


@dataclass
class FakeRecord:
    value: bytes
    offset: int


@dataclass
class FakeConsumer:
    batches: list[dict[str, list[FakeRecord]]]
    seeks: list[tuple[str, int]] = field(default_factory=list)
    commits: int = 0

    async def getmany(self, **_: Any) -> dict[str, list[FakeRecord]]:
        return self.batches.pop(0) if self.batches else {}

    def seek(self, tp: str, offset: int) -> None:
        self.seeks.append((tp, offset))

    async def commit(self) -> None:
        self.commits += 1


def _batch() -> dict[str, list[FakeRecord]]:
    return {
        "p0": [FakeRecord(b'{"event_id": "a"}', 10), FakeRecord(b"not json", 11)],
        "p1": [FakeRecord(b'{"event_id": "b"}', 7)],
    }


async def test_consumer_seeks_back_and_does_not_commit_on_failure() -> None:
    consumer = FakeConsumer(batches=[_batch(), _batch()])

    async def failing(_: list[dict[str, Any]]) -> None:
        raise RuntimeError("clickhouse down")

    with pytest.raises(RuntimeError):
        await consume_batch(consumer, "test", failing)
    assert consumer.seeks == [("p0", 10), ("p1", 7)]  # redelivered on the next poll
    assert consumer.commits == 0

    handled: list[dict[str, Any]] = []

    async def ok(envs: list[dict[str, Any]]) -> None:
        handled.extend(envs)

    assert await consume_batch(consumer, "test", ok) == 2  # malformed message skipped
    assert [e["event_id"] for e in handled] == ["a", "b"]
    assert consumer.commits == 1
    assert await consume_batch(consumer, "test", ok) == 0
    assert consumer.commits == 1


async def test_published_outbox_events_are_purged(client: AsyncTestClient[Any]) -> None:
    await register(client)
    async with get_sessionmaker()() as session:
        await session.execute(
            update(OutboxEvent).values(
                status=OutboxStatus.published, published_at=datetime(2000, 1, 1, tzinfo=UTC)
            )
        )
        await session.commit()
    total = len(await events())
    assert await cleanup_outbox(get_sessionmaker(), get_settings()) == total
    assert await events() == []
