"""AI-01: an organization's own provider (BYOK) gets labels exactly like the platform provider."""

from litestar import Litestar
from litestar.testing import AsyncTestClient

from tests.ai_pii_support import IVAN, PHONE, PHONE_DIGITS, labels, leaked
from tests.conftest import register
from tests.test_ai_assistant import ask, use
from tests.test_ai_providers import PLAIN, SETTINGS_URL, FakeCustom, gateway, provider_body, set_plan

__all__ = ["gateway"]


async def test_custom_provider_receives_labels(
    client: AsyncTestClient[Litestar], app: Litestar, gateway: FakeCustom
) -> None:
    org = await register(client)
    await set_plan(org, "business")
    default_llm = use(app)
    saved = await client.put(SETTINGS_URL, json=provider_body(), headers=org.h)
    assert saved.status_code == 200, saved.text
    gateway.calls.clear()
    gateway.reply = PLAIN

    r = await ask(client, org.h, message=f"Свяжись с {IVAN.full}: {IVAN.email}, {PHONE}")
    assert r.status_code == 200, r.text
    assert r.json()["provider_type"] == "custom" and default_llm.calls == []

    sent = gateway.calls[0]["messages"]
    assert leaked(sent, IVAN.first, IVAN.last, IVAN.email, PHONE_DIGITS) == []
    assert labels(sent, "EMAIL") and labels(sent, "PHONE") and labels(sent, "PERSON")
