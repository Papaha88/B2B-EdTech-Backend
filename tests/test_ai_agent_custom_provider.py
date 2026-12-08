import json
from unittest.mock import AsyncMock, patch

import pytest
from litestar.testing import AsyncTestClient

from app.config import get_settings
from tests.ai_worker_process import Workers, wait_run
from tests.conftest import register
from tests.fake_openai_provider import FakeProvider, Reply
from tests.test_ai_agent import PNG, ScriptedLLM, run_agent, send, start_conversation
from tests.test_ai_providers import SETTINGS_URL, set_plan

MODELS = [
    {
        "id": "company-agent",
        "name": "Company Agent",
        "supports_images": True,
        "supports_documents": True,
        "stream": True,
    },
    {"id": "company-text", "supports_tools": False, "temperature": 0.3, "max_output_tokens": 128},
]


async def test_company_provider_is_used_by_the_real_agent_worker(
    client: AsyncTestClient, provider: FakeProvider, workers: Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    other_org = await register(client)
    assert (await client.get(SETTINGS_URL, headers=org.h)).json()["custom_allowed"] is True
    _, worker_headers = await org.employee("employee-byok@example.com")
    monkeypatch.setattr(get_settings(), "ai_custom_provider_allow_insecure", True)
    body = {
        "base_url": provider.base_url,
        "api_key": "test-provider-key",
        "model_name": "company-agent",
        "models": MODELS,
        "is_agent_enabled": True,
    }

    denied = await client.put(SETTINGS_URL, headers=worker_headers, json=body)
    assert denied.status_code == 403
    invalid = await client.put(SETTINGS_URL, headers=org.h, json={**body, "models": [MODELS[0], MODELS[0]]})
    assert invalid.status_code == 422 and not provider.requests
    with patch("app.domains.assistant.providers.check_connection", AsyncMock(return_value=1)):
        saved = await client.put(SETTINGS_URL, headers=org.h, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["agent_provider_type"] == "custom"
    assert saved.json()["provider_type"] == "default"
    assert "test-provider-key" not in saved.text

    isolated = (await client.get("/api/v1/ai/models", headers=other_org.h)).json()
    assert all(not model["id"].startswith("company-") for model in isolated["models"])
    catalog = (await client.get("/api/v1/ai/models", headers=org.h)).json()
    assert catalog["default_model"] == "company-agent"
    assert [model["id"] for model in catalog["models"]] == ["company-agent", "company-text"]
    assert catalog["models"][0]["supports_images"] and catalog["models"][0]["streaming"]
    assert catalog["models"][1]["supports_tools"] is False

    monkeypatch.setattr(get_settings(), "ai_api_key", "")
    await workers.start(AI_API_KEY="", AI_CUSTOM_PROVIDER_ALLOW_INSECURE="true")
    provider.agent_replies = [Reply(text="Ответ агента компании")]
    chat = await start_conversation(client, org.h)
    assert chat["model"] == "company-agent"
    sent = await send(client, org.h, chat["id"], "Свяжись с person@example.com")
    assert sent.status_code == 202, sent.text
    finished = await wait_run(client, org.h, sent.json()["run"]["id"], max_wait=20)
    assert finished["status"] == "completed", finished
    assert finished["messages"][-1]["content"] == "Ответ агента компании"
    request = provider.agent_requests[0]
    assert request.model == "company-agent" and request.body["stream"] is True
    serialized = json.dumps(request.body["messages"])
    assert "person@example.com" not in serialized and "[EMAIL_" in serialized

    rejected = await send(
        client, org.h, chat["id"], "", model="company-text", files={"files": ("x.png", PNG, "image/png")}
    )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["errors"][0]["code"] == "MODEL_DOES_NOT_SUPPORT_IMAGES"
    sent = await send(client, org.h, chat["id"], "Текстовый запрос", model="company-text")
    assert sent.status_code == 202, sent.text
    finished = await wait_run(client, org.h, sent.json()["run"]["id"], max_wait=15)
    assert finished["status"] == "completed", finished
    request = provider.requests[-1]
    assert request.model == "company-text" and not request.is_agent
    assert request.body["temperature"] == 0.3 and request.body["max_completion_tokens"] == 128


async def test_queued_run_is_not_sent_after_company_provider_changes(
    client: AsyncTestClient, app, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    await set_plan(org, "business")
    monkeypatch.setattr(get_settings(), "ai_custom_provider_allow_insecure", True)
    chat = await start_conversation(client, org.h)
    body = {
        "base_url": provider.base_url,
        "api_key": "test-provider-key",
        "model_name": "company-agent",
        "models": MODELS,
        "is_agent_enabled": True,
    }
    with patch("app.domains.assistant.providers.check_connection", AsyncMock(return_value=1)):
        saved = await client.put(SETTINGS_URL, headers=org.h, json=body)
    assert saved.status_code == 200, saved.text
    sent = await send(client, org.h, chat["id"], "Сообщение для провайдера компании")
    assert sent.status_code == 202 and sent.json()["run"]["model"] == "company-agent", sent.text

    disabled = await client.put(SETTINGS_URL, headers=org.h, json={"is_agent_enabled": False})
    assert disabled.status_code == 200 and disabled.json()["agent_provider_type"] == "default", disabled.text
    assert len(disabled.json()["models"]) == 2 and disabled.json()["has_api_key"]
    builtin = ScriptedLLM()
    await run_agent(app, builtin)
    finished = await client.get(f"/api/v1/ai/runs/{sent.json()['run']['id']}", headers=org.h)
    assert finished.json()["status"] == "failed"
    assert "Настройки провайдера ИИ изменились" in finished.json()["error"]
    assert not builtin.requests and not provider.requests
