"""Retry account erasure work after its PostgreSQL transaction commits."""

import asyncio
from pathlib import Path

from sqlalchemy import select

from app.config import Settings
from app.db.base import utcnow
from app.db.models import AccountErasure
from app.domains.ai.attachments import remove
from app.domains.ai.stream import RedisEventBus
from app.workers.loops import SessionMaker, _forever


async def account_erasure_loop(sessionmaker: SessionMaker, settings: Settings, stop: asyncio.Event) -> None:
    import clickhouse_connect

    cache = RedisEventBus(settings.redis_url) if settings.redis_url else None

    async def step() -> float:
        async with sessionmaker() as session, session.begin():
            task = await session.scalar(
                select(AccountErasure)
                .where(AccountErasure.completed_at.is_(None))
                .order_by(AccountErasure.created_at, AccountErasure.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if task is None:
                return 5.0

            for key in task.attachment_keys:
                await remove(key, root=Path(settings.ai_attachment_storage_path))
            if cache is not None:
                for run_id in task.run_ids:
                    await cache.erase(run_id)

            client = await clickhouse_connect.get_async_client(
                host=settings.clickhouse_host,
                port=settings.clickhouse_port,
                username=settings.clickhouse_user,
                password=settings.clickhouse_password,
            )
            try:
                table = f"{settings.clickhouse_database}.events"
                if await client.command(f"EXISTS TABLE {table}"):
                    await client.command(
                        f"ALTER TABLE {table} DELETE WHERE "
                        "actor_id = toUUID(%(user_id)s) OR aggregate_id = toUUID(%(user_id)s) "
                        "OR positionCaseInsensitive(payload, %(user_id)s) > 0",
                        parameters={"user_id": str(task.id)},
                        settings={"mutations_sync": 2},
                    )
            finally:
                await client.close()

            task.attachment_keys = []
            task.run_ids = []
            task.completed_at = utcnow()
            return 0.0

    try:
        await _forever("account_erasure", stop, step)
    finally:
        if cache is not None:
            await cache.close()
