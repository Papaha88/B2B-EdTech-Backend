"""AI-01 storage contract: the label map lives encrypted in ai_pii_maps with a sliding TTL; settings guard."""

from datetime import UTC, datetime, timedelta

import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient
from pydantic import ValidationError

from app.config import Settings
from tests.ai_pii_support import IVAN, MARIA, PiiMap, pii_maps, plaintext_in, set_pii_map_expiry
from tests.conftest import register
from tests.test_ai_agent import ScriptedLLM, run_agent, say, send, start_conversation
from tests.test_ai_assistant import ask, j, use

DEFAULT_TTL = timedelta(days=30)


def assert_fresh_ttl(row: PiiMap) -> None:
    now = datetime.now(UTC)
    assert now + DEFAULT_TTL - timedelta(days=1) < row.expires_at <= now + DEFAULT_TTL + timedelta(days=1)


async def test_agent_conversation_map_is_encrypted_and_expires(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    await send(client, org.h, conv["id"], f"Напиши {IVAN.full} и {MARIA.full}: {IVAN.email}, {MARIA.email}")
    await run_agent(app, ScriptedLLM(say("Ок")))

    rows = await pii_maps()
    assert len(rows) == 1
    row = rows[0]
    assert (row.organization_id, row.scope_type, row.scope_id) == (org.id, "agent_conversation", conv["id"])
    assert row.mapping_enc
    raw = (IVAN.first, IVAN.last, IVAN.email, MARIA.first, MARIA.last, MARIA.email)
    assert plaintext_in(row.mapping_enc, *raw) == []
    assert_fresh_ttl(row)


async def test_assistant_thread_map_is_encrypted_and_scoped_to_the_thread(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    use(app, j(answer="Записал.", from_materials=False, lesson_ids=[]))
    answer = (await ask(client, org.h, message=f"Контакт куратора: {IVAN.full}, {IVAN.email}")).json()

    rows = await pii_maps()
    assert len(rows) == 1
    row = rows[0]
    assert (row.organization_id, row.scope_type, row.scope_id) == (
        org.id,
        "assistant_thread",
        answer["thread_id"],
    )
    assert plaintext_in(row.mapping_enc, IVAN.first, IVAN.last, IVAN.email) == []
    assert_fresh_ttl(row)


async def test_using_a_dialog_extends_its_map_ttl(client: AsyncTestClient[Litestar], app: Litestar) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    await send(client, org.h, conv["id"], f"Запомни {IVAN.email}")
    await run_agent(app, ScriptedLLM(say("Ок")))
    await set_pii_map_expiry(datetime.now(UTC) + timedelta(days=1))

    await send(client, org.h, conv["id"], f"Напомни про {IVAN.email}")
    await run_agent(app, ScriptedLLM(say("Ок")))

    rows = await pii_maps()
    assert len(rows) == 1
    assert_fresh_ttl(rows[0])


def test_off_mode_is_rejected_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("AI_PII_MODE", "mask")
    monkeypatch.setenv("AI_PII_KEY", "")
    assert Settings(_env_file=None).environment == "production"
    monkeypatch.setenv("AI_PII_MODE", "off")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_off_mode_is_allowed_outside_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AI_PII_MODE", "off")
    assert Settings(_env_file=None).ai_pii_mode == "off"


def test_mask_is_the_default_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_PII_MODE", raising=False)
    assert Settings(_env_file=None).ai_pii_mode == "mask"
