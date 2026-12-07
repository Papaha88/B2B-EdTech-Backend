"""ClickHouse access for the web process: one lazily connected client per application."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from clickhouse_connect.driver.asyncclient import AsyncClient
from clickhouse_connect.driver.exceptions import OperationalError
from litestar import Litestar
from litestar.datastructures import State

from app.config import get_settings
from app.core.errors import AppError
from app.db import clickhouse
from app.domains.analytics.ai_repository import AIAnalyticsRepository
from app.domains.analytics.ai_service import AIAnalyticsService
from app.domains.analytics.clickhouse_schema import ensure_schema

logger = logging.getLogger("app.analytics")

_connect_lock = asyncio.Lock()


class AnalyticsUnavailableError(AppError):
    status_code = 503
    code = "ANALYTICS_UNAVAILABLE"
    title = "Analytics store is unavailable"


@asynccontextmanager
async def store_errors() -> AsyncIterator[None]:
    try:
        yield
    except (OperationalError, OSError) as exc:
        logger.warning("ClickHouse is unavailable: %s", exc)
        raise AnalyticsUnavailableError("Аналитика временно недоступна. Попробуйте позже.") from exc


async def _client(state: State) -> AsyncClient:
    client: AsyncClient | None = getattr(state, "clickhouse", None)
    if client is not None:
        return client
    async with _connect_lock:
        client = getattr(state, "clickhouse", None)
        if client is None:
            settings = get_settings()
            async with store_errors():
                client = await clickhouse.connect(settings)
                await ensure_schema(client, settings.clickhouse_database)
            state.clickhouse = client
        return client


async def get_ai_analytics(state: State) -> AIAnalyticsService:
    client = await _client(state)
    return AIAnalyticsService(AIAnalyticsRepository(client, get_settings().clickhouse_database))


async def close_clickhouse(app: Litestar) -> None:
    client: AsyncClient | None = getattr(app.state, "clickhouse", None)
    if client is not None:
        app.state.clickhouse = None
        await client.close()
