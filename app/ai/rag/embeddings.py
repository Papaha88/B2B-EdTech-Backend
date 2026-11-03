"""Embedding providers for the knowledge base.

- ``openai``: the OpenAI-compatible gateway already used for chat (A6API).
- ``hash``: a local lexical embedder (hashed bag of word stems). No network, no
  key; finds passages that share words with the question but has no semantic
  understanding. Meant for development and as a degraded mode.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from app.infrastructure.config import Settings, get_settings

BATCH_SIZE = 64
_WORD = re.compile(r"\w+", re.UNICODE)


class Embedder(Protocol):
    signature: str
    dim: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Hashed bag of word stems (first 6 characters ≈ crude stemming for ru/en)."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.signature = f"hash:{dim}"

    def _vector(self, text: str) -> list[float]:
        counts: dict[str, int] = {}
        for word in _WORD.findall(text.lower()):
            if len(word) < 2:
                continue
            stem = word[:6]
            counts[stem] = counts.get(stem, 0) + 1
        vector = [0.0] * self.dim
        for stem, count in counts.items():
            digest = hashlib.md5(stem.encode()).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]


class OpenAIEmbedder:
    def __init__(self, *, api_key: str, base_url: str, model: str, dim: int, timeout: float) -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout)
        self._model = model
        self.dim = dim
        self.signature = f"openai:{model}:{dim}"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = texts[start : start + BATCH_SIZE]
            response = await self._client.embeddings.create(
                model=self._model, input=batch, dimensions=self.dim
            )
            vectors = [item.embedding for item in sorted(response.data, key=lambda d: d.index)]
            if len(vectors) != len(batch) or any(len(v) != self.dim for v in vectors):
                raise ValueError(
                    f"Embedding model returned unexpected vectors (expected dim {self.dim})"
                )
            out.extend(vectors)
        return out


_override: Embedder | None = None


def set_embedder(embedder: Embedder | None) -> None:
    """Install an embedder (tests / custom wiring); ``None`` restores the configured one."""
    global _override
    _override = embedder


def build_embedder(settings: Settings) -> Embedder:
    provider = settings.ai_embedding_provider
    has_key = bool(settings.ai_api_key.get_secret_value())
    if provider == "openai" or (provider == "auto" and has_key):
        return OpenAIEmbedder(
            api_key=settings.ai_api_key.get_secret_value(),
            base_url=settings.ai_base_url,
            model=settings.ai_embedding_model,
            dim=settings.ai_embedding_dim,
            timeout=float(settings.ai_request_timeout),
        )
    return HashEmbedder(settings.ai_embedding_dim)


def get_embedder() -> Embedder:
    return _override or build_embedder(get_settings())
