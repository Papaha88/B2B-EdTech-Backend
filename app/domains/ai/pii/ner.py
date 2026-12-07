"""Person-name detection in free text, off the event loop: a small process pool runs the NER model.

Texts are split into paragraphs; a paragraph is tagged once and its result is cached, so dialog history,
lesson texts and documents cost nothing on later requests. Paragraphs without a capitalised word are
skipped. Any failure (timeout, crashed process) raises: the caller must not send unmasked text.
"""

import asyncio
import logging
import os
import re
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from app.config import Settings, get_settings
from app.domains.ai.pii import ner_worker
from app.domains.ai.pii.cache import DetectionCache, Ranges
from app.domains.ai.pii.errors import PiiMaskingError
from app.domains.ai.pii.types import PiiKind, Span

logger = logging.getLogger("app.ai.pii")

PIECE_CHARS = 2_000
BATCH_CHARS = 4_000
# One BLAS thread per NER process: numpy otherwise starts a thread per host core, and under a container CPU
# quota (Kubernetes limits) they throttle each other — measured 5x slower at a 1-CPU limit.
SINGLE_THREAD_ENV = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")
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
    """Model loading and tagging are timed separately: a cold or CPU-starved process gets
    `AI_PII_NER_LOAD_TIMEOUT_SECONDS` to load the model, then every batch gets `AI_PII_NER_TIMEOUT_SECONDS`
    of its own compute (a batch waits for a free process before its clock starts). A batch that misses its
    deadline still finishes in the background and its result is cached, so a retry does not redo the work.
    """

    def __init__(self, settings: Settings) -> None:
        self._processes = max(1, settings.ai_pii_ner_processes)
        self._timeout = settings.ai_pii_ner_timeout_seconds
        self._load_timeout = settings.ai_pii_ner_load_timeout_seconds
        self._cache = DetectionCache(settings)
        self._executor: ProcessPoolExecutor | None = None
        self._loading: Future[list[Ranges]] | None = None
        self._slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
        self._late: set[asyncio.Task[None]] = set()

    def _semaphore(self) -> asyncio.Semaphore:
        """One slot per process, bound to the running loop (the process pool itself is loop-independent)."""
        loop = asyncio.get_running_loop()
        if self._slots is None or self._slots[0] is not loop:
            self._slots = (loop, asyncio.Semaphore(self._processes))
        return self._slots[1]

    def _pool(self) -> ProcessPoolExecutor:
        if self._executor is None:
            for name in SINGLE_THREAD_ENV:
                os.environ.setdefault(name, "1")
            self._executor = ProcessPoolExecutor(max_workers=self._processes, initializer=ner_worker.load)
        return self._executor

    def _reset(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._loading = None

    async def _ready(self) -> None:
        """Wait until the model is loaded; concurrent callers share one load."""
        if self._loading is None or (self._loading.done() and self._loading.exception() is not None):
            self._loading = self._pool().submit(ner_worker.detect_people, ["Иван Петров"])
        try:
            async with asyncio.timeout(self._load_timeout):
                await asyncio.shield(asyncio.wrap_future(self._loading))
        except TimeoutError:
            logger.error("PII NER model did not load in %ss", self._load_timeout)
            raise PiiMaskingError("ner_loading") from None
        except BrokenProcessPool:
            logger.error("PII NER process pool broke while loading; restarting it")
            self._reset()
            raise PiiMaskingError("ner_unavailable") from None

    async def warm_up(self) -> None:
        """Start the processes and load the model before the first request needs it."""
        await self._ready()

    def _remember_late(self, future: asyncio.Future[list[Ranges]], keys: list[str]) -> None:
        def store(done: asyncio.Future[list[Ranges]]) -> None:
            if done.cancelled() or done.exception() is not None:
                return
            task = asyncio.get_running_loop().create_task(
                self._cache.put_many(dict(zip(keys, done.result(), strict=True)))
            )
            self._late.add(task)
            task.add_done_callback(self._late.discard)

        future.add_done_callback(store)

    async def _run(self, batch: list[str], keys: list[str]) -> list[Ranges]:
        await self._ready()
        loop = asyncio.get_running_loop()
        slots = self._semaphore()
        await slots.acquire()
        try:
            future = loop.run_in_executor(self._pool(), ner_worker.detect_people, batch)
        except BaseException:
            slots.release()
            raise
        future.add_done_callback(lambda _: slots.release())
        try:
            async with asyncio.timeout(self._timeout):
                return await asyncio.shield(future)
        except TimeoutError:
            logger.error(
                "PII NER timed out after %ss on %s paragraphs (%s chars); finishing it in the background",
                self._timeout,
                len(batch),
                sum(len(text) for text in batch),
            )
            self._remember_late(future, keys)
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
            results = await asyncio.gather(*(self._run(batch, [keys[p] for p in batch]) for batch in batches))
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
