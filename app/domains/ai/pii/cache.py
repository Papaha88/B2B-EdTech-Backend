"""Cache of NER results per paragraph: lesson texts, documents and dialog history are tagged once.

Results hold only character offsets; keys are keyed hashes, so neither reveals the text. An in-process LRU
sits in front of Redis (shared by the API and workers); Redis failures only cost a recomputation.
"""

import json
import logging
from collections import OrderedDict

from app.config import Settings
from app.core.secrets import fingerprint

logger = logging.getLogger("app.ai.pii")

DETECTOR_VERSION = "ner4"
LOCAL_ENTRIES = 20_000

type Ranges = list[tuple[int, int]]


class DetectionCache:
    def __init__(self, settings: Settings) -> None:
        self._ttl = settings.ai_pii_detection_cache_ttl_seconds
        self._local: OrderedDict[str, Ranges] = OrderedDict()
        self._redis = None
        if settings.redis_url:
            import redis.asyncio as redis

            self._redis = redis.from_url(settings.redis_url, decode_responses=True)

    @staticmethod
    def key(text: str) -> str:
        return f"edtech:ai:pii:{DETECTOR_VERSION}:{fingerprint(text.encode(), purpose='pii')}"

    def _remember(self, key: str, ranges: Ranges) -> None:
        self._local[key] = ranges
        self._local.move_to_end(key)
        while len(self._local) > LOCAL_ENTRIES:
            self._local.popitem(last=False)

    async def get_many(self, keys: list[str]) -> dict[str, Ranges]:
        found: dict[str, Ranges] = {}
        missing: list[str] = []
        for key in keys:
            if key in self._local:
                self._local.move_to_end(key)
                found[key] = self._local[key]
            else:
                missing.append(key)
        if missing and self._redis is not None:
            try:
                values = await self._redis.mget(missing)
            except Exception as exc:
                logger.warning("PII detection cache read failed: %s", type(exc).__name__)
                return found
            for key, raw in zip(missing, values, strict=True):
                if raw is not None:
                    ranges = [(int(a), int(b)) for a, b in json.loads(raw)]
                    self._remember(key, ranges)
                    found[key] = ranges
        return found

    async def put_many(self, entries: dict[str, Ranges]) -> None:
        for key, ranges in entries.items():
            self._remember(key, ranges)
        if not entries or self._redis is None:
            return
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for key, ranges in entries.items():
                    pipe.set(key, json.dumps(ranges), ex=self._ttl)
                await pipe.execute()
        except Exception as exc:
            logger.warning("PII detection cache write failed: %s", type(exc).__name__)

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
