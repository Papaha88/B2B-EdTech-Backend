"""Transport and compatibility layer for the web client (docs/AGENTS.md §22).

One ASGI middleware that

- redirects plain HTTP to HTTPS (optional) and adds HSTS on HTTPS responses;
- stamps every response with ``X-App-Version`` (and ``X-Min-Client-Version``);
- marks API responses ``Cache-Control: no-store`` unless the endpoint set its
  own policy, so neither the HTTP cache nor a service worker honouring HTTP
  caching can replay stale authenticated data;
- rejects API calls from a web-client build older than ``MIN_CLIENT_VERSION``
  with ``426 CLIENT_OUTDATED`` so an old cached app shell prompts for an update
  instead of misbehaving against a newer API.

Plus ``GET /version`` for the client to check compatibility.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from litestar import get

from app.infrastructure.config import Settings

API_VERSION = "v1"
CLIENT_VERSION_HEADER = "x-client-version"

_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+){0,3})")


def parse_version(value: str | None) -> tuple[int, ...] | None:
    """``"1.4.0"`` / ``"v1.4"`` → ``(1, 4, 0)`` / ``(1, 4)``; ``None`` if unparsable."""
    match = _VERSION_RE.match((value or "").strip())
    return tuple(int(p) for p in match.group(1).split(".")) if match else None


def is_outdated(client: str | None, minimum: str) -> bool:
    """True only when both versions parse and the client is below the minimum.

    A missing or malformed client version is not blocked: non-browser callers
    (curl, Swagger, integrations) do not send it.
    """
    required, actual = parse_version(minimum), parse_version(client)
    if required is None or actual is None:
        return False
    width = max(len(required), len(actual))
    pad = lambda v: v + (0,) * (width - len(v))  # noqa: E731
    return pad(actual) < pad(required)


def _header(scope: dict[str, Any], name: str) -> str | None:
    for key, value in scope.get("headers", []):
        if key.decode("latin-1").lower() == name:
            return value.decode("latin-1")
    return None


def delivery_middleware(settings: Settings):
    """Build the middleware factory for ``Litestar(middleware=[...])``."""
    api_prefix = settings.api_prefix
    hsts = settings.hsts_seconds
    exempt = {f"{api_prefix}/version", f"{api_prefix}/health"}

    def factory(app: Any) -> Any:
        async def middleware(scope, receive, send):
            if scope["type"] != "http":
                await app(scope, receive, send)
                return

            path: str = scope["path"]
            https = scope.get("scheme") == "https"
            is_api = path == api_prefix or path.startswith(api_prefix + "/")

            if settings.https_redirect and not https and path != f"{api_prefix}/health":
                host = _header(scope, "host") or "localhost"
                query = scope.get("query_string", b"").decode("latin-1")
                location = f"https://{host}{path}" + (f"?{query}" if query else "")
                await _respond(send, 308, {"Location": location}, b"")
                return

            if (
                is_api
                and settings.min_client_version
                and path not in exempt
                and not path.startswith(f"{api_prefix}/schema")
                and is_outdated(_header(scope, CLIENT_VERSION_HEADER), settings.min_client_version)
            ):
                body = {
                    "type": "https://api.edtech.local/errors/client_outdated",
                    "title": "Client update required",
                    "status": 426,
                    "code": "CLIENT_OUTDATED",
                    "detail": "This version of the app is no longer supported. Reload to update.",
                    "min_client_version": settings.min_client_version,
                    "request_id": str(scope.get("request_id") or uuid.uuid4()),
                }
                await _respond(
                    send,
                    426,
                    {
                        "Content-Type": "application/json",
                        "Cache-Control": "no-store",
                        "X-App-Version": settings.app_version,
                        "X-Min-Client-Version": settings.min_client_version,
                    },
                    json.dumps(body).encode(),
                )
                return

            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = message.setdefault("headers", [])
                    present = {k.decode("latin-1").lower() for k, _ in headers}

                    def add(name: str, value: str) -> None:
                        if name.lower() not in present:
                            headers.append((name.encode("latin-1"), value.encode("latin-1")))

                    add("X-App-Version", settings.app_version)
                    if settings.min_client_version:
                        add("X-Min-Client-Version", settings.min_client_version)
                    if is_api:
                        add("Cache-Control", "no-store")
                    if https and hsts > 0:
                        add("Strict-Transport-Security", f"max-age={hsts}; includeSubDomains")
                await send(message)

            await app(scope, receive, send_wrapper)

        return middleware

    return factory


async def _respond(send, status: int, headers: dict[str, str], body: bytes) -> None:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    raw.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": body})


def version_handler(settings: Settings):
    """``GET /version``: what the client needs to decide whether it must update."""

    @get("/version", tags=["meta"])
    async def version() -> dict[str, Any]:
        return {
            "app_version": settings.app_version,
            "api_version": API_VERSION,
            "min_client_version": settings.min_client_version or None,
            "server_time": datetime.now(timezone.utc).isoformat(),
        }

    return version


__all__ = ["delivery_middleware", "is_outdated", "parse_version", "version_handler"]
