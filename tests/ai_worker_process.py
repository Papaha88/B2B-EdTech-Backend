"""Runs the real worker process (`python -m app.workers`) against a fake provider for black-box tests."""

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TypedDict

from litestar import Litestar
from litestar.testing import AsyncTestClient

from tests.fake_openai_provider import FakeProvider

TERMINAL = {"completed", "failed", "cancelled", "awaiting_confirmation"}
ROOT = Path(__file__).resolve().parent.parent

Client = AsyncTestClient[Litestar]


class MessageView(TypedDict):
    role: str
    content: str | None
    is_error: bool


class RunView(TypedDict):
    id: str
    status: str
    error: str | None
    tool_calls: int
    messages: list[MessageView]


@dataclass
class Worker:
    process: asyncio.subprocess.Process
    log: Path

    @property
    def alive(self) -> bool:
        return self.process.returncode is None

    def output(self) -> str:
        return self.log.read_text(errors="replace")

    def terminate(self) -> None:
        if self.alive:
            self.process.send_signal(signal.SIGTERM)

    async def exited(self, max_wait: float) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.process.wait(), max_wait)
        return not self.alive


@dataclass
class Workers:
    provider: FakeProvider
    directory: Path
    started: list[Worker] = field(default_factory=list)
    _logs: list[IO[bytes]] = field(default_factory=list)

    def _open_log(self, path: Path) -> IO[bytes]:
        handle = path.open("wb")
        self._logs.append(handle)
        return handle

    async def start(self, **overrides: str) -> Worker:
        env = {
            **os.environ,
            "PYTHONUNBUFFERED": "1",
            "AI_API_KEY": "test-key",
            "AI_BASE_URL": self.provider.base_url,
            "AI_WEB_SEARCH_URL": self.provider.search_url,
            "WORKER_LOOPS": "ai_agent",
            "WORKER_LOOPS_EXCLUDE": "",
            "WORKER_POLL_INTERVAL": "1",
            "AI_WORKER_DRAIN_SECONDS": "1",
            "AI_WARMUP_IDLE_SECONDS": "0",
            **overrides,
        }
        log = self.directory / f"worker-{len(self.started)}.log"
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.workers",
            cwd=ROOT,
            env=env,
            stdout=self._open_log(log),
            stderr=asyncio.subprocess.STDOUT,
        )
        worker = Worker(process, log)
        self.started.append(worker)
        return worker

    async def close(self) -> None:
        for worker in self.started:
            worker.terminate()
            if not await worker.exited(15):
                worker.process.kill()
                await worker.process.wait()
        for handle in self._logs:
            handle.close()


async def eventually(predicate: Callable[[], bool], max_wait: float, step: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return predicate()


async def get_run(client: Client, headers: dict[str, str], run_id: str) -> RunView:
    response = await client.get(f"/api/v1/ai/runs/{run_id}", headers=headers)
    assert response.status_code == 200, response.text
    run: RunView = response.json()
    return run


async def wait_run(client: Client, headers: dict[str, str], run_id: str, max_wait: float) -> RunView:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    run = await get_run(client, headers, run_id)
    while run["status"] not in TERMINAL and loop.time() < deadline:
        await asyncio.sleep(0.2)
        run = await get_run(client, headers, run_id)
    return run


async def submit(client: Client, headers: dict[str, str], content: str) -> str:
    conversation = await client.post("/api/v1/ai/conversations", json={}, headers=headers)
    assert conversation.status_code == 201, conversation.text
    posted = await client.post(
        f"/api/v1/ai/conversations/{conversation.json()['id']}/messages",
        json={"content": content},
        headers=headers,
    )
    assert posted.status_code == 202, posted.text
    run_id: str = posted.json()["run"]["id"]
    return run_id


async def default_model_name(client: Client, headers: dict[str, str]) -> str:
    catalog = (await client.get("/api/v1/ai/models", headers=headers)).json()
    name: str = next(m["name"] for m in catalog["models"] if m["id"] == catalog["default_model"])
    return name


def readable_russian(text: str | None) -> bool:
    if not text:
        return False
    technical = ("Error", "Exception", "Traceback", "Timeout", "HTTP", "asyncio", "httpx", "openai")
    has_cyrillic = any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in text)
    return has_cyrillic and not any(token in text for token in technical)
