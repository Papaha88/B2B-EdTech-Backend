"""API process lifespan of the NER pool: the model is loaded before the process takes traffic (the pod turns
ready only after it), so the first requests do not wait for it. A failed load is only logged."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from litestar import Litestar

from app.domains.ai.pii.ner import close_ner, warm_up_ner


@asynccontextmanager
async def ner_lifespan(_: Litestar) -> AsyncIterator[None]:
    await warm_up_ner()
    try:
        yield
    finally:
        await close_ner()
