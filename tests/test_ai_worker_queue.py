"""AI agent queue in the real worker process: warm-up, prompt pick-up, loop selection, graceful drain.

The worker runs as `python -m app.workers` and talks to a local OpenAI-compatible fake provider.
"""

import asyncio

import pytest

from tests.ai_worker_process import Client, Workers, eventually, get_run, readable_russian, submit, wait_run
from tests.conftest import events, register
from tests.fake_openai_provider import FakeProvider, Reply

STARTUP = 30.0


async def test_worker_warms_up_the_default_model_once_on_start(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    worker = await workers.start(AI_WARMUP_IDLE_SECONDS="0")
    assert await eventually(lambda: len(provider.requests) >= 1, STARTUP), worker.output()
    await asyncio.sleep(3)
    assert len(provider.requests) == 1, [r.body for r in provider.requests]
    warmup = provider.requests[0]
    assert not warmup.is_agent
    catalog = (await client.get("/api/v1/ai/models", headers=org.h)).json()
    assert warmup.model == catalog["default_model"]
    assert worker.alive


async def test_worker_warms_up_again_after_an_idle_period(provider: FakeProvider, workers: Workers) -> None:
    worker = await workers.start(AI_WARMUP_IDLE_SECONDS="2")
    assert await eventually(lambda: len(provider.warmup_requests) >= 1, STARTUP), worker.output()
    assert await eventually(lambda: len(provider.warmup_requests) >= 2, 10), worker.output()
    first, second = provider.warmup_requests[:2]
    assert second.at - first.at >= 1.5
    assert not provider.agent_requests and worker.alive


@pytest.mark.parametrize("failure", ["provider_error", "no_answer"])
async def test_failed_warm_up_neither_stops_the_worker_nor_blocks_runs(
    client: Client, provider: FakeProvider, workers: Workers, failure: str
) -> None:
    if failure == "provider_error":
        provider.warmup_reply = Reply(status=500, error="warm-up exploded")
    else:
        provider.warmup_reply = Reply(hang_before_first=True, headers_first=False)
    provider.agent_replies = [Reply(text="Ответ после прогрева.")]
    org = await register(client)
    worker = await workers.start(AI_WARMUP_IDLE_SECONDS="0")
    assert await eventually(lambda: len(provider.warmup_requests) >= 1, STARTUP), worker.output()
    run_id = await submit(client, org.h, "Привет")
    run = await wait_run(client, org.h, run_id, 20)
    assert run["status"] == "completed", (run, worker.output())
    assert run["messages"][-1]["content"] == "Ответ после прогрева."
    assert worker.alive


async def test_new_run_is_picked_up_without_waiting_for_the_poll_interval(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    worker = await workers.start(WORKER_POLL_INTERVAL="30")
    await eventually(lambda: len(provider.warmup_requests) >= 1, STARTUP)
    await asyncio.sleep(3)
    loop = asyncio.get_running_loop()
    submitted_at = loop.time()
    run_id = await submit(client, org.h, "Привет")
    run = await wait_run(client, org.h, run_id, 10)
    assert run["status"] == "completed", (run, worker.output())
    assert loop.time() - submitted_at < 5
    assert provider.agent_requests[0].at - submitted_at < 3


async def test_run_queued_while_no_worker_listened_is_still_picked_up_by_polling(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    run_id = await submit(client, org.h, "Привет")
    assert (await get_run(client, org.h, run_id))["status"] == "queued"
    worker = await workers.start(WORKER_POLL_INTERVAL="1")
    run = await wait_run(client, org.h, run_id, STARTUP)
    assert run["status"] == "completed", (run, worker.output())


async def test_excluded_ai_loop_does_not_process_runs(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    await workers.start(WORKER_LOOPS="ai_agent", WORKER_LOOPS_EXCLUDE="ai_agent")
    run_id = await submit(client, org.h, "Привет")
    await asyncio.sleep(8)
    assert (await get_run(client, org.h, run_id))["status"] == "queued"
    assert provider.requests == []


async def test_shutdown_lets_the_in_flight_run_finish_and_claims_nothing_new(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    provider.agent_replies = [Reply(text="Длинный ответ, который пишется по частям.", pieces=6, interval=0.5)]
    worker = await workers.start(AI_WORKER_DRAIN_SECONDS="15")
    in_flight = await submit(client, org.h, "Напиши длинный ответ")
    assert await eventually(lambda: len(provider.agent_requests) == 1, STARTUP), worker.output()

    loop = asyncio.get_running_loop()
    stopped_at = loop.time()
    worker.terminate()
    late = await submit(client, org.h, "Ещё один запрос")
    assert await worker.exited(14), worker.output()
    assert loop.time() - stopped_at < 12

    finished = await get_run(client, org.h, in_flight)
    assert finished["status"] == "completed", (finished, worker.output())
    assert finished["messages"][-1]["content"] == "Длинный ответ, который пишется по частям."
    assert (await get_run(client, org.h, late))["status"] == "queued"
    assert len(provider.agent_requests) == 1


async def test_shutdown_fails_a_run_that_outlives_the_drain_window(
    client: Client, provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    provider.agent_replies = [Reply(text="слово " * 200, pieces=200, interval=0.3)]
    worker = await workers.start(AI_WORKER_DRAIN_SECONDS="2")
    run_id = await submit(client, org.h, "Пиши долго")
    assert await eventually(lambda: len(provider.agent_requests) == 1, STARTUP), worker.output()
    await asyncio.sleep(1)

    worker.terminate()
    assert await worker.exited(15), worker.output()
    run = await get_run(client, org.h, run_id)
    assert run["status"] == "failed", (run, worker.output())
    assert readable_russian(run["error"]), run["error"]
    last = run["messages"][-1]
    assert last["role"] == "assistant" and last["is_error"]
    assert await events("ai.run_failed")
