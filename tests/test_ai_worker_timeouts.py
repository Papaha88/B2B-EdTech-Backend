"""Inactivity timeouts of AI agent runs, checked against the real worker process and a fake provider."""

import asyncio
import re

import pytest

from app.config import get_settings
from app.db.session import get_sessionmaker
from app.workers.ai import claim_next_run
from tests.ai_worker_process import (
    Client,
    Workers,
    default_model_name,
    eventually,
    get_run,
    readable_russian,
    submit,
    wait_run,
)
from tests.conftest import events, register
from tests.fake_openai_provider import FakeProvider, Reply

STARTUP = 30.0


@pytest.mark.parametrize("headers_first", [True, False], ids=["stream_opened", "no_response_headers"])
async def test_model_that_does_not_start_answering_fails_the_run_with_a_clear_message(
    client: Client, provider: FakeProvider, workers: Workers, headers_first: bool
) -> None:
    org = await register(client)
    model = await default_model_name(client, org.h)
    provider.agent_replies = [Reply(hang_before_first=True, headers_first=headers_first)]
    worker = await workers.start(AI_FIRST_TOKEN_TIMEOUT_SECONDS="2")
    run_id = await submit(client, org.h, "Привет")
    assert await eventually(lambda: len(provider.agent_requests) == 1, STARTUP), worker.output()
    loop = asyncio.get_running_loop()
    asked_at = loop.time()

    run = await wait_run(client, org.h, run_id, 15)
    assert run["status"] == "failed", (run, worker.output())
    assert loop.time() - asked_at < 12
    expected = re.compile(
        rf"Модель {re.escape(model)} не начала отвечать за 2 секунд\w*\. "
        r"Попробуйте ещё раз или выберите другую модель\."
    )
    assert run["error"] is not None and expected.fullmatch(run["error"]), run["error"]
    last = run["messages"][-1]
    assert last["role"] == "assistant" and last["is_error"]
    assert last["content"] is not None and expected.search(last["content"]), last["content"]
    assert await events("ai.run_failed")
    assert worker.alive


async def test_stream_that_stops_in_the_middle_fails_the_run(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    provider.agent_replies = [Reply(text="Начинаю отвечать и замолкаю", pieces=4, stall_after=2)]
    worker = await workers.start(AI_FIRST_TOKEN_TIMEOUT_SECONDS="30", AI_STREAM_IDLE_TIMEOUT_SECONDS="2")
    run_id = await submit(client, org.h, "Привет")
    assert await eventually(lambda: len(provider.agent_requests) == 1, STARTUP), worker.output()
    loop = asyncio.get_running_loop()
    asked_at = loop.time()

    run = await wait_run(client, org.h, run_id, 15)
    assert run["status"] == "failed", (run, worker.output())
    assert loop.time() - asked_at < 12
    assert readable_russian(run["error"]), run["error"]
    assert run["error"] is not None and "не начала отвечать" not in run["error"]
    last = run["messages"][-1]
    assert last["role"] == "assistant" and last["is_error"]
    assert worker.alive


async def test_hanging_action_fails_the_run_with_the_action_name(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    provider.agent_replies = [Reply(tool=("web_search", {"query": "охрана труда на складе"}))]
    worker = await workers.start(AI_TOOL_TIMEOUT_SECONDS="2", AI_WEB_TIMEOUT_SECONDS="60")
    run_id = await submit(client, org.h, "Найди в интернете про охрану труда")
    assert await eventually(lambda: provider.search_hits == 1, STARTUP), worker.output()
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    run = await wait_run(client, org.h, run_id, 15)
    assert run["status"] == "failed", (run, worker.output())
    assert loop.time() - started_at < 12
    assert run["error"] is not None and re.match(r"Действие «.+» не завершилось за 2 секунд", run["error"]), (
        run["error"]
    )
    assert len(provider.agent_requests) == 1
    assert worker.alive


async def test_long_run_that_keeps_working_is_neither_timed_out_nor_reclaimed(
    client: Client, provider: FakeProvider, workers: Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    answer = "Подробный отчёт по всем отделам компании, собранный по шагам."
    provider.agent_replies = [
        Reply(tool=("call_api", {"method": "GET", "path": "/departments"}), pieces=6, interval=0.8),
        Reply(text=answer, pieces=8, interval=0.8, first_delay=1.5),
    ]
    monkeypatch.setattr(get_settings(), "ai_run_stale_after_seconds", 3)
    worker = await workers.start(
        AI_FIRST_TOKEN_TIMEOUT_SECONDS="2",
        AI_STREAM_IDLE_TIMEOUT_SECONDS="2",
        AI_TOOL_TIMEOUT_SECONDS="2",
        AI_HEARTBEAT_INTERVAL_SECONDS="1",
        AI_RUN_STALE_AFTER_SECONDS="3",
    )
    run_id = await submit(client, org.h, "Собери отчёт по отделам")
    assert await eventually(lambda: len(provider.agent_requests) == 1, STARTUP), worker.output()

    loop = asyncio.get_running_loop()
    started_at = loop.time()
    run = await get_run(client, org.h, run_id)
    while run["status"] == "running" and loop.time() - started_at < 40:
        assert await claim_next_run(get_sessionmaker()) is None
        await asyncio.sleep(0.5)
        run = await get_run(client, org.h, run_id)

    assert run["status"] == "completed", (run, worker.output())
    assert loop.time() - started_at > 8
    assert run["tool_calls"] == 1
    assert run["messages"][-1]["content"] == answer
    assert len(provider.agent_requests) == 2
