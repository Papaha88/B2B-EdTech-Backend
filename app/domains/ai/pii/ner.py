"""Person-name detection in free text, off the event loop: a small process pool runs the NER model.

Texts are split into paragraphs; a paragraph is tagged once and its result is cached, so dialog history,
lesson texts and documents cost nothing on later requests. Paragraphs without a capitalised word are
skipped. Any failure (timeout, crashed process) raises: the caller must not send unmasked text.
"""

import asyncio
import logging
import re
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from app.config import Settings, get_settings
from app.domains.ai.pii import ner_worker
from app.domains.ai.pii.cache import DetectionCache, Ranges
from app.domains.ai.pii.errors import PiiMaskingError
from app.domains.ai.pii.types import PiiKind, Span

logger = logging.getLogger("app.ai.pii")

PIECE_CHARS = 2_000
BATCH_CHARS = 20_000
_LINE = re.compile(r"[^\n]+")
_CAPITALISED = re.compile(r"(?<![^\W\d_])[A-ZА-ЯЁ][a-zа-яё]")


def _pieces(text: str) -> Iterator[tuple[int, str]]:
    for line in _LINE.finditer(text):
        start, chunk = line.start(), line.group()
        while len(chunk) > PIECE_CHARS:
            cut = chunk.rfind(" ", PIECE_CHARS // 2, PIECE_CHARS)
            cut = cut if cut > 0 else PIECE_CHARS
            yield start, chunk[:cut]
            start, chunk = start + cut, chunk[cut:]
        if _CAPITALISED.search(chunk):
            yield start, chunk


def _batches(texts: list[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for text in texts:
        if batch and size + len(text) > BATCH_CHARS:
            yield batch
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        yield batch


class NerPool:
    def __init__(self, settings: Settings) -> None:
        self._processes = max(1, settings.ai_pii_ner_processes)
        self._timeout = settings.ai_pii_ner_timeout_seconds
        self._cache = DetectionCache(settings)
        self._executor: ProcessPoolExecutor | None = None
        self._slots = asyncio.Semaphore(self._processes * 2)

    def _pool(self) -> ProcessPoolExecutor:
        if self._executor is None:
            self._executor = ProcessPoolExecutor(max_workers=self._processes, initializer=ner_worker.load)
        return self._executor

    def _reset(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    async def warm_up(self) -> None:
        """Start the processes and load the model before the first request needs it."""
        await self._run(["Иван Петров"])

    async def _run(self, batch: list[str]) -> list[Ranges]:
        loop = asyncio.get_running_loop()
        async with self._slots:
            try:
                async with asyncio.timeout(self._timeout):
                    return await loop.run_in_executor(self._pool(), ner_worker.detect_people, batch)
            except TimeoutError:
                logger.error("PII NER timed out after %ss on %s paragraphs", self._timeout, len(batch))
                raise PiiMaskingError("ner_timeout") from None
            except BrokenProcessPool:
                logger.error("PII NER process pool broke; restarting it")
                self._reset()
                raise PiiMaskingError("ner_unavailable") from None

    async def detect(self, texts: list[str]) -> list[list[Span]]:
        """Person-name spans of every text, offsets relative to that text."""
        pieces = [list(_pieces(text)) for text in texts]
        unique = list(dict.fromkeys(piece for found in pieces for _, piece in found))
        keys = {piece: self._cache.key(piece) for piece in unique}
        cached = await self._cache.get_many(list(keys.values()))
        tagged = {piece: cached[keys[piece]] for piece in unique if keys[piece] in cached}
        missing = [piece for piece in unique if piece not in tagged]
        if missing:
            batches = list(_batches(missing))
            results = await asyncio.gather(*(self._run(batch) for batch in batches))
            fresh = {
                piece: ranges
                for batch, ranges_list in zip(batches, results, strict=True)
                for piece, ranges in zip(batch, ranges_list, strict=True)
            }
            tagged.update(fresh)
            await self._cache.put_many({keys[piece]: ranges for piece, ranges in fresh.items()})
        return [
            [
                Span(PiiKind.person, offset + start, offset + end)
                for offset, piece in found
                for start, end in tagged[piece]
            ]
            for found in pieces
        ]

    async def close(self) -> None:
        self._reset()
        await self._cache.close()


_pool: NerPool | None = None


def get_ner() -> NerPool:
    global _pool
    if _pool is None:
        _pool = NerPool(get_settings())
    return _pool


async def warm_up_ner() -> None:
    """Load the model at process start; a failure only delays it to the first request."""
    if get_settings().ai_pii_mode != "mask":
        return
    try:
        await get_ner().warm_up()
    except Exception:
        logger.exception("PII NER warm-up failed; it will start on the first request")


async def close_ner() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
