"""API process lifespan of the NER pool: the model is loaded before traffic arrives and stopped on exit."""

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
