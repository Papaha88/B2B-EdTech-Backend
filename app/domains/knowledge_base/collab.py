"""Client of the collab service (Hocuspocus) for server-side edits of live documents.

Content changes made by the server (accepted proposals, restored versions) go through the collab service,
so that everyone who has the page open sees them at once and the Yjs state stays the source of truth.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx
import msgspec

from app.config import get_settings
from app.core.errors import AppError
from app.domains.knowledge_base.content.schema import JSON, Node, normalize_doc

logger = logging.getLogger("app.kb.collab")
SECRET_HEADER = "X-Collab-Secret"


class CollabUnavailableError(AppError):
    status_code = 503
    code = "COLLAB_UNAVAILABLE"
    title = "The collaboration service is unavailable"


@dataclass(frozen=True, slots=True)
class Applied:
    statuses: dict[str, str]  # operation id → applied | conflict
    content: Node


class Collab(Protocol):
    async def apply(self, document_id: uuid.UUID, operations: list[dict[str, object]]) -> Applied: ...

    async def replace(self, document_id: uuid.UUID, doc: Node) -> Node: ...


class _ApplyResponse(msgspec.Struct):
    statuses: dict[str, str]
    content: dict[str, object]


class _ReplaceResponse(msgspec.Struct):
    content: dict[str, object]


def _as_json(value: dict[str, object]) -> JSON:
    return msgspec.json.decode(msgspec.json.encode(value))


class HttpCollab:
    async def _post(self, path: str, body: dict[str, object]) -> bytes:
        settings = get_settings()
        if not settings.collab_internal_url or not settings.collab_internal_secret:
            raise CollabUnavailableError("The collaboration service is not configured")
        try:
            async with httpx.AsyncClient(timeout=settings.collab_request_timeout_seconds) as client:
                response = await client.post(
                    settings.collab_internal_url.rstrip("/") + path,
                    content=msgspec.json.encode(body),
                    headers={
                        SECRET_HEADER: settings.collab_internal_secret,
                        "Content-Type": "application/json",
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("collab request %s failed: %s", path, exc)
            raise CollabUnavailableError() from exc
        if response.status_code != 200:
            logger.warning(
                "collab request %s answered %s: %s", path, response.status_code, response.text[:300]
            )
            raise CollabUnavailableError()
        return response.content

    async def apply(self, document_id: uuid.UUID, operations: list[dict[str, object]]) -> Applied:
        raw = await self._post(f"/internal/documents/{document_id}/apply", {"operations": list(operations)})
        parsed = msgspec.json.decode(raw, type=_ApplyResponse)
        return Applied(statuses=parsed.statuses, content=normalize_doc(_as_json(parsed.content)))

    async def replace(self, document_id: uuid.UUID, doc: Node) -> Node:
        raw = await self._post(f"/internal/documents/{document_id}/replace", {"content": dict(doc)})
        parsed = msgspec.json.decode(raw, type=_ReplaceResponse)
        return normalize_doc(_as_json(parsed.content))


_client: Collab = HttpCollab()


def get_client() -> Collab:
    return _client


def set_client(client: Collab) -> None:
    """Tests replace the HTTP client with an in-process fake."""
    global _client
    _client = client
