"""AI-01: an expired label map is deleted by the periodic cleanup, a live one stays."""

from datetime import UTC, datetime, timedelta

from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.db.session import get_sessionmaker
from tests.ai_pii_support import IVAN, MARIA, pii_maps, set_pii_map_expiry
from tests.conftest import register
from tests.test_ai_agent import ScriptedLLM, run_agent, say, send, start_conversation


async def test_expired_maps_are_removed_by_cleanup(client: AsyncTestClient[Litestar], app: Litestar) -> None:
    from app.domains.ai.pii.store import cleanup_expired

    org = await register(client)
    old = await start_conversation(client, org.h)
    live = await start_conversation(client, org.h)
    await send(client, org.h, old["id"], f"Запомни {IVAN.email}")
    await send(client, org.h, live["id"], f"Запомни {MARIA.email}")
    await run_agent(app, ScriptedLLM(say("Ок"), say("Ок")))
    assert {row.scope_id for row in await pii_maps()} == {old["id"], live["id"]}

    await set_pii_map_expiry(datetime.now(UTC) - timedelta(minutes=1), scope_id=old["id"])
    assert await cleanup_expired(get_sessionmaker()) == 1

    assert [row.scope_id for row in await pii_maps()] == [live["id"]]
    assert await cleanup_expired(get_sessionmaker()) == 0
