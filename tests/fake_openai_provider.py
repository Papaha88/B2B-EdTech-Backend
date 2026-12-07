"""A local OpenAI-compatible Chat Completions server for black-box tests of the AI worker process.

Requests that carry tools come from agent runs and are answered from `agent_replies` in order;
requests without tools (warm-up) are answered with `warmup_reply`. `GET /search` imitates SearXNG
and never answers until the server is closed, so a `web_search` action hangs.
"""

import asyncio
import json
import socket
import uuid
from dataclasses import dataclass, field

from aiohttp import web

JsonObject = dict[str, object]


@dataclass(frozen=True)
class Reply:
    text: str = "Готово."
    tool: tuple[str, JsonObject] | None = None
    status: int = 200
    error: str = ""
    headers_first: bool = True
    hang_before_first: bool = False
    first_delay: float = 0.0
    interval: float = 0.0
    pieces: int = 1
    stall_after: int | None = None


@dataclass
class Received:
    body: JsonObject
    at: float

    @property
    def is_agent(self) -> bool:
        return bool(self.body.get("tools"))

    @property
    def model(self) -> object:
        return self.body.get("model")


@dataclass
class FakeProvider:
    agent_replies: list[Reply] = field(default_factory=list)
    warmup_reply: Reply = field(default_factory=lambda: Reply(text="ok"))
    requests: list[Received] = field(default_factory=list)
    search_hits: int = 0
    base_url: str = ""
    search_url: str = ""
    _release: asyncio.Event = field(default_factory=asyncio.Event)
    _runner: web.AppRunner | None = None

    @property
    def agent_requests(self) -> list[Received]:
        return [r for r in self.requests if r.is_agent]

    @property
    def warmup_requests(self) -> list[Received]:
        return [r for r in self.requests if not r.is_agent]

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._complete)
        app.router.add_get("/search", self._search)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        await web.SockSite(self._runner, sock).start()
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self.search_url = f"http://127.0.0.1:{port}/search"

    async def close(self) -> None:
        self._release.set()
        if self._runner is not None:
            await self._runner.cleanup()

    async def _search(self, request: web.Request) -> web.Response:
        self.search_hits += 1
        await self._release.wait()
        return web.json_response({"results": []})

    async def _complete(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        assert isinstance(body, dict)
        received = Received(body=body, at=asyncio.get_running_loop().time())
        self.requests.append(received)
        if received.is_agent:
            reply = self.agent_replies.pop(0) if self.agent_replies else Reply()
        else:
            reply = self.warmup_reply
        model = str(body.get("model"))
        if reply.status != 200:
            return web.json_response(
                {"error": {"message": reply.error, "type": "server_error", "code": None}},
                status=reply.status,
                headers={"retry-after-ms": "10"},
            )
        if not body.get("stream"):
            if reply.hang_before_first:
                await self._release.wait()
            await asyncio.sleep(reply.first_delay)
            return web.json_response(_completion(model, reply))
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        if reply.headers_first:
            await response.prepare(request)
            await response.write(b": processing\n\n")
        if reply.hang_before_first:
            await self._release.wait()
            return response
        await asyncio.sleep(reply.first_delay)
        if not reply.headers_first:
            await response.prepare(request)
        include_usage = isinstance(body.get("stream_options"), dict)
        for index, chunk in enumerate(_chunks(model, reply, include_usage)):
            if reply.stall_after is not None and index == reply.stall_after:
                await self._release.wait()
                return response
            if index and reply.interval:
                await asyncio.sleep(reply.interval)
            await response.write(chunk)
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response


def _split(text: str, pieces: int) -> list[str]:
    size = max(1, -(-len(text) // max(1, pieces)))
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def _sse(model: str, delta: JsonObject, finish: str | None = None) -> bytes:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


def _chunks(model: str, reply: Reply, include_usage: bool) -> list[bytes]:
    chunks: list[bytes] = []
    if reply.tool is not None:
        name, arguments = reply.tool
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        chunks.append(
            _sse(
                model,
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": ""},
                        }
                    ],
                },
            )
        )
        encoded = json.dumps(arguments, ensure_ascii=False)
        for piece in _split(encoded, max(1, reply.pieces - 1)):
            chunks.append(_sse(model, {"tool_calls": [{"index": 0, "function": {"arguments": piece}}]}))
        finish = "tool_calls"
    else:
        for index, piece in enumerate(_split(reply.text, reply.pieces)):
            delta: JsonObject = {"content": piece}
            if index == 0:
                delta["role"] = "assistant"
            chunks.append(_sse(model, delta))
        finish = "stop"
    chunks.append(_sse(model, {}, finish))
    if include_usage:
        usage = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": [],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        chunks.append(b"data: " + json.dumps(usage).encode() + b"\n\n")
    return chunks


def _completion(model: str, reply: Reply) -> JsonObject:
    message: JsonObject = {"role": "assistant", "content": reply.text}
    finish = "stop"
    if reply.tool is not None:
        name, arguments = reply.tool
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
                }
            ],
        }
        finish = "tool_calls"
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
