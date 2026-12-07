"""User-facing errors of failed AI agent runs and the settings that tune the AI queue."""

import json
from collections.abc import Awaitable, Callable

import pytest
from litestar import Litestar

from app.config import Settings
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.llm import Delta, LLMError, LLMResult
from tests.ai_worker_process import Client
from tests.conftest import register
from tests.test_ai_agent import run_agent, send, start_conversation
from tests.test_ai_stream_rollback import read_sse

OVERLOADED = "Сервис ИИ перегружен. Попробуйте через минуту."
UNAVAILABLE = "Сервис ИИ временно недоступен. Попробуйте ещё раз."
RAW_DETAIL = "upstream-cluster-7 quota_bucket=org-42 Incorrect API key sk-provider-raw"


class ProviderFailure:
    def __init__(self, status: int | None) -> None:
        self.status = status

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        on_delta: Callable[[Delta], Awaitable[None]] | None = None,
    ) -> LLMResult:
        if on_delta is not None:
            await on_delta(Delta("text", "Начинаю"))
        if self.status is None:
            raise LLMError(f"Connection to the AI provider failed: {RAW_DETAIL}")
        raise LLMError(f"AI provider returned HTTP {self.status}: {RAW_DETAIL}", status_code=self.status)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, OVERLOADED),
        (500, UNAVAILABLE),
        (502, UNAVAILABLE),
        (503, UNAVAILABLE),
        (401, UNAVAILABLE),
        (None, UNAVAILABLE),
    ],
)
async def test_provider_failure_is_shown_as_a_friendly_message(
    client: Client, app: Litestar, status: int | None, expected: str
) -> None:
    org = await register(client)
    conversation = await start_conversation(client, org.h)
    posted = (await send(client, org.h, conversation["id"], "Привет")).json()
    run_id = posted["run"]["id"]
    await run_agent(app, ProviderFailure(status))

    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["status"] == "failed"
    assert run["error"] == expected
    last = run["messages"][-1]
    assert last["role"] == "assistant" and last["is_error"] and expected in last["content"]

    stream = await read_sse(client, posted["run"]["stream_url"])
    assert stream[-1]["event"] == "run_failed" and stream[-1]["data"]["error"] == expected

    detail = (await client.get(f"/api/v1/ai/conversations/{conversation['id']}", headers=org.h)).json()
    exposed = json.dumps([run, stream, detail], ensure_ascii=False)
    assert RAW_DETAIL not in exposed
    assert "upstream-cluster-7" not in exposed and "sk-provider-raw" not in exposed


def test_queue_settings_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.ai_first_token_timeout_seconds == 60
    assert settings.ai_stream_idle_timeout_seconds == 60
    assert settings.ai_tool_timeout_seconds == 120
    assert settings.ai_heartbeat_interval_seconds == 15
    assert settings.ai_run_stale_after_seconds == 120
    assert settings.ai_worker_drain_seconds == 60
    assert settings.ai_warmup_idle_seconds == 600
    assert not settings.worker_loops
    assert not settings.worker_loops_exclude


def test_queue_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "AI_FIRST_TOKEN_TIMEOUT_SECONDS": "5",
        "AI_STREAM_IDLE_TIMEOUT_SECONDS": "6",
        "AI_TOOL_TIMEOUT_SECONDS": "7",
        "AI_HEARTBEAT_INTERVAL_SECONDS": "8",
        "AI_RUN_STALE_AFTER_SECONDS": "9",
        "AI_WORKER_DRAIN_SECONDS": "10",
        "AI_WARMUP_IDLE_SECONDS": "0",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)
    for name, value in values.items():
        assert getattr(settings, name.lower()) == int(value), name
