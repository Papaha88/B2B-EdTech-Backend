import asyncio
import socket

import httpx
import pytest

from app.config import Settings
from app.domains.ai import web
from app.domains.ai.web import (
    PublicResolver,
    WebToolInputError,
    _html_to_text,
    _validate_public_url,
)


@pytest.fixture
def search_transport(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    original_client = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        return original_client(**kwargs, transport=httpx.MockTransport(handler))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "First", "url": "https://example.com/1", "content": "Snippet", "score": 2},
                    {"title": "Second", "url": "https://example.com/2", "content": "Other"},
                ],
                "unresponsive_engines": [["engine", "timeout"]],
            },
        )

    monkeypatch.setattr(web.httpx, "AsyncClient", client)
    return requests


async def test_searxng_search(search_transport: list[httpx.Request]) -> None:
    settings = Settings(_env_file=None, ai_web_search_url="http://searxng:8080/search", ai_web_max_results=1)
    result = await web._search("  learning  ", settings)
    request = search_transport[0]
    assert request.method == "GET"
    assert str(request.url).startswith("http://searxng:8080/search?")
    assert dict(request.url.params) == {"q": "learning", "format": "json", "categories": "general"}
    assert result == {
        "query": "learning",
        "results": [{"title": "First", "url": "https://example.com/1", "content": "Snippet", "score": 2}],
        "unresponsive_engines": [["engine", "timeout"]],
    }


async def test_disabled_search(search_transport: list[httpx.Request]) -> None:
    result = await web._search("learning", Settings(_env_file=None, ai_web_search_url=""))
    assert "AI_WEB_SEARCH_URL" in result["error"]
    assert not search_transport


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (403, b"Forbidden", "Enable search.formats"),
        (429, b"Rate limited", "HTTPStatusError"),
        (200, b"<html>not JSON</html>", "JSONDecodeError"),
        (200, b'{"results": {}}', "invalid results list"),
        (200, b"{}", "invalid results list"),
    ],
)
async def test_searxng_errors(monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, error: str) -> None:
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, content=body))
    monkeypatch.setattr(
        web.httpx, "AsyncClient", lambda **kwargs: original_client(**kwargs, transport=transport)
    )
    result = await web._search("learning", Settings(_env_file=None))
    assert error in result["error"]


async def test_search_response_size_limit(search_transport: list[httpx.Request]) -> None:
    result = await web._search("learning", Settings(_env_file=None, ai_web_max_response_bytes=10))
    assert "maximum size" in result["error"]


def test_public_url_validation() -> None:
    assert _validate_public_url("https://example.com/docs") == "https://example.com/docs"
    for url in (
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "https://localhost/",
        "https://user:password@example.com/",
        "ftp://example.com/",
        "https://example.com:8443/",
    ):
        with pytest.raises(WebToolInputError):
            _validate_public_url(url)


def test_html_extraction_removes_scripts_and_returns_links() -> None:
    text, links = _html_to_text(
        "<html><script>ignore()</script><h1>Title</h1><p>Useful text</p>"
        '<a href="/next">Next page</a><a href="javascript:alert(1)">bad link</a></html>',
        "text/html",
    )
    assert "ignore" not in text
    assert "Title" in text and "Useful text" in text
    assert links == [{"url": "/next", "text": "Next page"}]


async def test_public_resolver_rejects_private_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeLoop:
        async def getaddrinfo(self, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(WebToolInputError):
        await PublicResolver().resolve("public-looking.example", 443, socket.AF_UNSPEC)


async def test_public_resolver_pins_validated_address(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeLoop:
        async def getaddrinfo(self, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: FakeLoop())
    entries = await PublicResolver().resolve("public.example", 443, socket.AF_UNSPEC)
    assert entries[0]["host"] == "93.184.216.34"
