import asyncio
import socket

import pytest

from app.domains.ai.web import (
    PublicResolver,
    WebToolInputError,
    _html_to_text,
    _validate_public_url,
)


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
