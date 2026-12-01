"""Cross-cutting HTTP middleware: delivery (HTTPS/HSTS/client version/cache), request id, security headers."""

import re
from typing import Any

from litestar.datastructures import MutableScopeHeaders
from litestar.enums import ScopeType
from litestar.middleware import ASGIMiddleware
from litestar.serialization import encode_json
from litestar.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.core.errors import problem_body
from app.core.request_context import normalize_request_id, set_request_id

API_PREFIX = "/api/v1"
_VERSION_EXEMPT = (f"{API_PREFIX}/version", f"{API_PREFIX}/health", f"{API_PREFIX}/schema")


def parse_version(raw: str | None) -> tuple[int, ...] | None:
    if not raw:
        return None
    match = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", raw)
    if not match:
        return None
    return tuple(int(p) if p else 0 for p in match.groups())


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def _send_json(
    send: Send, status: int, body: dict[str, Any], headers: list[tuple[bytes, bytes]]
) -> None:
    payload = encode_json(body)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload, "more_body": False})


class RequestIdMiddleware(ASGIMiddleware):
    """Accepts a sane incoming X-Request-ID or generates one; exposes it to audit/errors and the response."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: Scope, receive: Receive, send: Send, next_app: ASGIApp) -> None:
        request_id = normalize_request_id(_header(scope, b"x-request-id"))
        scope["request_id"] = request_id  # type: ignore[typeddict-unknown-key]
        set_request_id(request_id)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableScopeHeaders.from_message(message)
                headers["X-Request-ID"] = request_id
            await send(message)

        await next_app(scope, receive, send_wrapper)


class DeliveryMiddleware(ASGIMiddleware):
    """HTTPS redirect, client-version gate (426), version/cache/HSTS response headers."""

    scopes = (ScopeType.HTTP,)

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.min_version = parse_version(settings.min_client_version)

    async def handle(self, scope: Scope, receive: Receive, send: Send, next_app: ASGIApp) -> None:
        settings = self.settings
        path: str = scope["path"]
        scheme = scope.get("scheme", "http")

        if settings.https_redirect and scheme == "http" and path != f"{API_PREFIX}/health":
            host = _header(scope, b"host") or "localhost"
            query = scope.get("query_string", b"").decode("latin-1")
            location = f"https://{host}{path}" + (f"?{query}" if query else "")
            await send(
                {"type": "http.response.start", "status": 308, "headers": [(b"location", location.encode())]}
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        if self.min_version and not path.startswith(_VERSION_EXEMPT):
            client_version = parse_version(_header(scope, b"x-client-version"))
            if client_version is not None and client_version < self.min_version:
                set_request_id(normalize_request_id(_header(scope, b"x-request-id")))
                body = problem_body(
                    426,
                    "CLIENT_OUTDATED",
                    "Client outdated",
                    "Web client is outdated, please reload the application",
                    extra={"min_client_version": settings.min_client_version},
                )
                await _send_json(
                    send,
                    426,
                    body,
                    [
                        (b"x-app-version", settings.app_version.encode()),
                        (b"x-min-client-version", settings.min_client_version.encode()),
                        (b"cache-control", b"no-store"),
                    ],
                )
                return

        is_api = path.startswith("/api/")
        hsts = settings.effective_hsts_max_age

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableScopeHeaders.from_message(message)
                headers["X-App-Version"] = settings.app_version
                if settings.min_client_version:
                    headers["X-Min-Client-Version"] = settings.min_client_version
                if is_api and "cache-control" not in headers:
                    headers["Cache-Control"] = "no-store"
                if scheme == "https" and hsts > 0:
                    headers["Strict-Transport-Security"] = f"max-age={hsts}; includeSubDomains"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        await next_app(scope, receive, send_wrapper)
