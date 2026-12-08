"""ClickHouse connection factory shared by the analytics consumer, erasure and the admin analytics API."""

import clickhouse_connect
from clickhouse_connect.driver.asyncclient import AsyncClient

from app.config import Settings


async def connect(settings: Settings) -> AsyncClient:
    return await clickhouse_connect.get_async_client(
        host=settings.clickhouse_host,
        port=settings.clickhouse_port,
        username=settings.clickhouse_user,
        password=settings.clickhouse_password,
    )
