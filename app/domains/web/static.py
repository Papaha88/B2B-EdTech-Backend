"""Serving the built web client (SPA) from STATIC_DIR, never shadowing /api/v1."""

import hashlib
import mimetypes
from pathlib import Path
from typing import Any

import anyio
from litestar import Request, Response, route
from litestar.enums import HttpMethod
from litestar.exceptions import NotFoundException
from litestar.handlers import HTTPRouteHandler

from app.config import Settings

NO_CACHE_FILES = {"index.html", "sw.js", "service-worker.js", "manifest.webmanifest", "manifest.json"}


def _cache_control(rel: str) -> str:
    if rel.startswith("assets/"):
        return "public, max-age=31536000, immutable"
    return "no-cache"


def _resolve(root: Path, raw: str) -> tuple[Path, str] | None:
    rel = raw.strip("/")
    parts = [p for p in rel.split("/") if p]
    if any(p.startswith(".") or p in {"..", "~"} for p in parts):
        return None
    if not parts:
        return root / "index.html", "index.html"
    candidate = (root / Path(*parts)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate, "/".join(parts)
    if "." not in parts[-1]:  # SPA route
        return root / "index.html", "index.html"
    return None


def build_static_handlers(settings: Settings) -> list[HTTPRouteHandler]:
    if not settings.static_dir:
        return []
    root = Path(settings.static_dir).resolve()

    @route(
        ["/", "/{file_path:path}"],
        http_method=[HttpMethod.GET, HttpMethod.HEAD],
        exclude_from_auth=True,
        include_in_schema=False,
    )
    async def serve_static(request: Request[Any, Any, Any], file_path: str = "/") -> Response[bytes]:
        if file_path.lstrip("/").startswith("api/") or file_path.lstrip("/") == "api":
            raise NotFoundException()
        resolved = _resolve(root, file_path)
        if resolved is None or not resolved[0].is_file():
            raise NotFoundException()
        path, rel = resolved
        content = await anyio.Path(path).read_bytes()
        etag = '"' + hashlib.sha1(content, usedforsecurity=False).hexdigest() + '"'
        headers = {"ETag": etag, "Cache-Control": _cache_control(rel)}
        if path.name in {"sw.js", "service-worker.js"}:
            headers["Service-Worker-Allowed"] = "/"
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.name.endswith(".webmanifest"):
            media_type = "application/manifest+json"
        if request.headers.get("if-none-match") == etag:
            return Response(content=b"", status_code=304, headers=headers, media_type=media_type)
        body = b"" if request.method == HttpMethod.HEAD else content
        return Response(content=body, headers=headers, media_type=media_type)

    return [serve_static]
