"""AI-01 for agent inputs: attached documents are masked text, and a masking failure blocks the run."""

from pathlib import Path

import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.config import get_settings
from app.domains.ai.llm import LLMResult
from tests.ai_pii_support import IVAN, Messages, dump, labels, leaked
from tests.conftest import events, register
from tests.test_ai_agent import XLSX, ScriptedLLM, make_pdf, run_agent, say, send, start_conversation
from tests.test_ai_stream_rollback import read_sse

PDF_PHONE = "+7 916 123-45-67"
NATIVE_PDF_MODELS = (
    'default_model = "native-doc"\n'
    "[[models]]\n"
    'id = "native-doc"\n'
    "supports_images = true\n"
    "supports_documents = true\n"
    'document_mode = "native"\n'
)


async def test_documents_reach_the_provider_as_masked_text_even_for_native_pdf_models(
    client: AsyncTestClient[Litestar], app: Litestar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = tmp_path / "models.toml"
    models.write_text(NATIVE_PDF_MODELS)
    monkeypatch.setattr(get_settings(), "ai_models_file", str(models))
    org = await register(client)
    conv = await start_conversation(client, org.h, model="native-doc")
    pdf = make_pdf(f"Contact {IVAN.email} phone {PDF_PHONE}")
    posted = await send(
        client,
        org.h,
        conv["id"],
        "Сделай урок по этим файлам",
        files=[
            ("files", ("contacts.pdf", pdf, "application/pdf")),
            ("files", ("staff.xlsx", XLSX, "application/octet-stream")),
        ],
    )
    assert posted.status_code == 202, posted.text
    seen: dict[str, object] = {}

    def inspect(messages: Messages) -> LLMResult:
        seen["content"] = messages[-1]["content"]
        return say("Принято")

    await run_agent(app, ScriptedLLM(inspect))

    content = seen["content"]
    parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
    assert all(part["type"] != "file" for part in parts), [part["type"] for part in parts]
    sent = dump(content)
    assert "JVBERi0" not in sent and "application/pdf;base64" not in sent
    assert leaked(sent, IVAN.email, PDF_PHONE, "ivan@example.com") == []
    assert len(labels(sent, "EMAIL")) >= 2 and labels(sent, "PHONE")


async def test_masking_failure_fails_the_run_without_calling_the_provider(
    client: AsyncTestClient[Litestar], app: Litestar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "ai_pii_key", "too-short")
    org = await register(client)
    conv = await start_conversation(client, org.h)
    run = (await send(client, org.h, conv["id"], f"Напиши {IVAN.full} на {IVAN.email}")).json()["run"]
    llm = ScriptedLLM(say("Отправлено"))
    await run_agent(app, llm)

    assert llm.requests == []
    finished = (await client.get(f"/api/v1/ai/runs/{run['id']}", headers=org.h)).json()
    assert finished["status"] == "failed"
    stream = await read_sse(client, run["stream_url"])
    assert stream[-1]["event"] == "run_failed"
    assert await events("ai.run_failed")
