"""Serving the built web client (PWA) with cache headers an offline app needs.

The rules (docs/AGENTS.md §22):

- ``index.html``, the service worker and the manifest are always revalidated
  (``no-cache``): a stale copy of any of them would pin users to an old build
  or stop the browser from noticing an update.
- Fingerprinted build output under ``assets/`` is immutable for a year.
- Everything else (icons, fonts, …) is revalidated through ETag.
- A missing file with an extension is a real 404, never ``index.html``: a
  service worker that precaches or fetches ``/assets/app.js`` must not be
  handed HTML. Only extension-less paths fall back to ``index.html`` (SPA routes).
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from litestar import Request, get, head
from litestar.response import Response

from app.api.errors import NotFoundError

IMMUTABLE_PREFIXES = ("assets/",)
SERVICE_WORKER_FILES = frozenset({"sw.js", "service-worker.js"})
MANIFEST_FILES = frozenset({"manifest.webmanifest", "manifest.json"})

CACHE_REVALIDATE = "no-cache"
CACHE_IMMUTABLE = "public, max-age=31536000, immutable"

CONTENT_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain",
    ".map": "application/json",
    ".wasm": "application/wasm",
}


@dataclass(frozen=True)
class Resolved:
    path: Path
    rel: str  # posix path relative to the root
    spa_fallback: bool = False


def resolve(root: Path, url_path: str) -> Resolved | None:
    """Map a request path to a file under ``root``; ``None`` means 404."""
    rel = unquote(url_path).lstrip("/")
    if "\\" in rel or "\x00" in rel:
        return None
    parts = [p for p in rel.split("/") if p]
    if any(p == ".." or p.startswith(".") for p in parts):  # traversal, dotfiles
        return None

    root = root.resolve()
    index = root / "index.html"
    if not parts:
        return Resolved(index, "index.html") if index.is_file() else None

    candidate = (root / "/".join(parts)).resolve()
    if root in candidate.parents and candidate.is_file():
        return Resolved(candidate, "/".join(parts))
    if "." not in parts[-1] and index.is_file():  # client-side route
        return Resolved(index, "index.html", spa_fallback=True)
    return None


def content_type(rel: str) -> str:
    return CONTENT_TYPES.get(Path(rel).suffix.lower(), "application/octet-stream")


def cache_headers(rel: str) -> dict[str, str]:
    """Cache policy for a served file (see module docstring)."""
    name = rel.rsplit("/", 1)[-1]
    if name in SERVICE_WORKER_FILES:
        # The worker may control the whole origin even when served from a subpath.
        return {"Cache-Control": CACHE_REVALIDATE, "Service-Worker-Allowed": "/"}
    if rel == "index.html" or name in MANIFEST_FILES:
        return {"Cache-Control": CACHE_REVALIDATE}
    if rel.startswith(IMMUTABLE_PREFIXES):
        return {"Cache-Control": CACHE_IMMUTABLE}
    return {"Cache-Control": CACHE_REVALIDATE}


_etags: dict[tuple[str, int, int], str] = {}


def _etag(path: Path, data: bytes) -> str:
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _etags:
        if len(_etags) > 2048:
            _etags.clear()
        _etags[key] = '"' + hashlib.sha1(data).hexdigest()[:20] + '"'
    return _etags[key]


def _matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    candidates = [c.strip().removeprefix("W/") for c in if_none_match.split(",")]
    return "*" in candidates or etag in candidates


def static_handlers(root: Path, api_prefix: str) -> list:
    """GET/HEAD catch-all routes serving ``root``; they never shadow the API."""

    async def build(request: Request, *, with_body: bool) -> Response:
        path = request.url.path
        if path == api_prefix or path.startswith(api_prefix + "/"):
            raise NotFoundError("Resource not found")  # unknown API route: JSON 404, not HTML
        found = resolve(root, path)
        if found is None:
            raise NotFoundError("Resource not found")

        data = await asyncio.to_thread(found.path.read_bytes)
        etag = _etag(found.path, data)
        headers = {**cache_headers(found.rel), "ETag": etag}
        if _matches(request.headers.get("if-none-match"), etag):
            return Response(content=None, status_code=304, headers=headers)
        return Response(
            content=data if with_body else None,
            status_code=200,
            media_type=content_type(found.rel),
            headers={**headers, "Content-Length": str(len(data))} if not with_body else headers,
        )

    @get(
        ["/", "/{path:path}"],
        include_in_schema=False,
        opt={"exclude_from_auth": True},
    )
    async def serve(request: Request) -> Response:
        return await build(request, with_body=True)

    @head(
        ["/", "/{path:path}"],
        include_in_schema=False,
        opt={"exclude_from_auth": True},
    )
    async def serve_head(request: Request) -> Response[None]:
        return await build(request, with_body=False)

    return [serve, serve_head]
