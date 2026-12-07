"""Text embeddings through the OpenAI-compatible API (optional: without them search is full-text only)."""

import asyncio
import logging
import time
from typing import Protocol

from app.config import get_settings
from app.domains.ai.pii.guard import masking_enabled, opened, require_masked
from app.domains.ai.pii.masker import redact_for_embedding
from app.domains.ai.pii.ner import get_ner

logger = logging.getLogger("app.kb.embeddings")

COOLDOWN_SECONDS = 600  # after a failure do not call the provider again for a while


class Embedder(Protocol):
    model: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    def __init__(self, model: str) -> None:
        from openai import AsyncOpenAI

        settings = get_settings()
        self.model = model
        self._batch = settings.ai_embedding_batch_size
        self._client = AsyncOpenAI(
            api_key=settings.ai_api_key or "not-configured",
            base_url=settings.ai_base_url,
            timeout=settings.ai_request_timeout_seconds,
            max_retries=1,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        require_masked()
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch):
            response = await self._client.embeddings.create(
                model=self.model, input=texts[start : start + self._batch]
            )
            vectors.extend(item.embedding for item in sorted(response.data, key=lambda d: d.index))
        return vectors


_override: Embedder | None = None
_cached: Embedder | None = None
_disabled_until = 0.0


def set_embedder(embedder: Embedder | None) -> None:
    """Tests / alternative providers: replace the embedder (None restores the configured one)."""
    global _override, _cached, _disabled_until
    _override, _cached, _disabled_until = embedder, None, 0.0


def get_embedder() -> Embedder | None:
    global _cached
    if _override is not None:
        return _override
    settings = get_settings()
    if not settings.ai_embedding_model or not settings.ai_api_key:
        return None
    if _cached is None or _cached.model != settings.ai_embedding_model:
        _cached = OpenAIEmbedder(settings.ai_embedding_model)
    return _cached


def active_model() -> str | None:
    embedder = get_embedder()
    return embedder.model if embedder else None


async def _embed_masked(embedder: Embedder, texts: list[str]) -> list[list[float]]:
    """Personal data never reaches the embeddings API: it is replaced with bare `[KIND]` placeholders."""
    if not masking_enabled():
        return await embedder.embed(texts)
    redacted = await redact_for_embedding(texts, get_ner())
    with opened():
        return await embedder.embed(redacted)


async def embed_texts(
    texts: list[str], *, max_seconds: float | None = None
) -> tuple[list[list[float]], str] | None:
    """Vectors and the model that produced them, or None when embeddings are off or the provider failed."""
    global _disabled_until
    embedder = get_embedder()
    if embedder is None or not texts or time.monotonic() < _disabled_until:
        return None
    try:
        vectors = await asyncio.wait_for(_embed_masked(embedder, texts), timeout=max_seconds)
    except Exception as exc:
        _disabled_until = time.monotonic() + COOLDOWN_SECONDS
        logger.warning("embeddings unavailable (%s): falling back to full-text search", type(exc).__name__)
        return None
    if len(vectors) != len(texts):
        logger.warning("embeddings API returned %s vectors for %s texts", len(vectors), len(texts))
        return None
    return vectors, embedder.model
