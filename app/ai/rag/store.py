"""Vector store (Qdrant): vectors and identifiers only.

The store is a *candidate generator*. Chunk text, versions and permissions live
in PostgreSQL and are re-checked there for every hit (``retrieval``), so a stale
or foreign point can never reach a prompt. The search itself still refuses to
run without a tenant and an explicit lesson scope — an unfiltered search is not
expressible through this class.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from app.infrastructure.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VectorPoint:
    id: uuid.UUID
    vector: list[float]
    organization_id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_version_id: uuid.UUID


class QdrantStore:
    def __init__(self, client: Any, collection: str, dim: int) -> None:
        self._client = client
        self.collection = collection
        self.dim = dim
        self._ready = False

    async def ensure(self) -> None:
        if self._ready:
            return
        from qdrant_client import models

        existing = {c.name for c in (await self._client.get_collections()).collections}
        if self.collection not in existing:
            await self._client.create_collection(
                self.collection,
                vectors_config=models.VectorParams(size=self.dim, distance=models.Distance.COSINE),
            )
            for field in ("organization_id", "lesson_id", "lesson_version_id"):
                await self._client.create_payload_index(
                    self.collection, field, models.PayloadSchemaType.KEYWORD
                )
        self._ready = True

    async def upsert(self, points: list[VectorPoint]) -> None:
        if not points:
            return
        from qdrant_client import models

        await self.ensure()
        await self._client.upsert(
            self.collection,
            points=[
                models.PointStruct(
                    id=str(p.id),
                    vector=p.vector,
                    payload={
                        "organization_id": str(p.organization_id),
                        "lesson_id": str(p.lesson_id),
                        "lesson_version_id": str(p.lesson_version_id),
                    },
                )
                for p in points
            ],
        )

    async def delete_ids(self, ids: list[uuid.UUID]) -> None:
        if not ids:
            return
        from qdrant_client import models

        await self.ensure()
        await self._client.delete(
            self.collection, points_selector=models.PointIdsList(points=[str(i) for i in ids])
        )

    async def delete_lesson(self, lesson_id: uuid.UUID) -> None:
        """Remove every point of a lesson (lesson ids are globally unique)."""
        from qdrant_client import models

        await self.ensure()
        await self._client.delete(
            self.collection,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="lesson_id", match=models.MatchValue(value=str(lesson_id))
                        )
                    ]
                )
            ),
        )

    async def search(
        self,
        vector: list[float],
        *,
        organization_id: uuid.UUID,
        lesson_ids: list[uuid.UUID],
        version_ids: list[uuid.UUID],
        limit: int,
    ) -> list[tuple[uuid.UUID, float]]:
        """Nearest chunks inside one tenant, restricted to the given lessons and versions."""
        if not organization_id or not lesson_ids or not version_ids:
            return []  # fail closed: never search without a scope
        from qdrant_client import models

        await self.ensure()
        result = await self._client.query_points(
            self.collection,
            query=vector,
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="organization_id", match=models.MatchValue(value=str(organization_id))
                    ),
                    models.FieldCondition(
                        key="lesson_id", match=models.MatchAny(any=[str(i) for i in lesson_ids])
                    ),
                    models.FieldCondition(
                        key="lesson_version_id",
                        match=models.MatchAny(any=[str(i) for i in version_ids]),
                    ),
                ]
            ),
            limit=limit,
            with_payload=False,
        )
        return [(uuid.UUID(str(p.id)), float(p.score)) for p in result.points]


_override: QdrantStore | None = None
_cached: tuple[tuple[str, str, str, int], QdrantStore] | None = None


def set_vector_store(store: QdrantStore | None) -> None:
    """Install a store (tests / custom wiring); ``None`` restores the configured one."""
    global _override
    _override = store


def collection_name(settings: Settings, signature: str) -> str:
    """One collection per embedding signature: switching model/dimension never mixes spaces."""
    return f"{settings.qdrant_collection}_{hashlib.sha1(signature.encode()).hexdigest()[:8]}"


def get_vector_store(signature: str | None = None) -> QdrantStore | None:
    """The configured store, or ``None`` when knowledge-base search is disabled."""
    global _cached
    if _override is not None:
        return _override
    settings = get_settings()
    if not settings.qdrant_url:
        return None
    from app.ai.rag.embeddings import get_embedder

    signature = signature or get_embedder().signature
    key = (settings.qdrant_url, settings.qdrant_collection, signature, settings.ai_embedding_dim)
    if _cached is None or _cached[0] != key:
        from qdrant_client import AsyncQdrantClient

        client = AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key.get_secret_value() or None,
        )
        _cached = (key, QdrantStore(client, collection_name(settings, signature), settings.ai_embedding_dim))
    return _cached[1]


def rag_enabled() -> bool:
    return _override is not None or bool(get_settings().qdrant_url)
