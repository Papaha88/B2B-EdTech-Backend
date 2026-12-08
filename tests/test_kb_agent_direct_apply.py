"""An approved knowledge-base edit is applied at once when the author may apply it.

Requirement (user): in "ask for permission" mode the agent asked whether to edit the page, the user allowed it,
and the agent still left a pending proposal that needed a second approval. The edit must be applied right away.

Contract: `POST /kb/documents/{id}/proposals` takes an optional boolean `apply` (default `false`). With `apply: true`
and the approve level on the page the proposal is applied in the same request; without the approve level it stays
`pending` as before.
"""

import json
from typing import Any

import pytest
from litestar.testing import AsyncTestClient

from app.domains.ai.llm import ToolCall
from app.domains.ai.tools import AGENT_HEADER
from tests.conftest import Org, register
from tests.test_ai_agent import ScriptedLLM, api, run_agent, say, send, start_conversation, tools
from tests.test_knowledge_base import (
    API,
    FakeCollab,
    collab_secret,
    fake_collab,
    page,
    paragraph,
    space,
    store,
)

__all__ = ["collab_secret", "fake_collab"]

ORIGINAL = "Заявление за 2 недели."
CHANGED = "Заявление за 3 недели."
APPLIED = {"applied", "partially_applied"}


async def vacation_page(client: AsyncTestClient[Any], org: Org) -> str:
    s = await space(org, "Компания")
    doc = await page(org, s["id"], "Отпуск")
    await store(client, doc["id"], [paragraph("Отпуск 28 дней.", id="b1"), paragraph(ORIGINAL, id="b2")])
    return str(doc["id"])


def edit_body(apply: bool | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "summary": "Уточнить срок",
        "operations": [{"op": "replace", "block_id": "b2", "markdown": CHANGED}],
    }
    if apply is not None:
        body["apply"] = apply
    return body


async def markdown(client: AsyncTestClient[Any], h: dict[str, str], document_id: str) -> str:
    r = await client.get(f"{API}/kb/documents/{document_id}/markdown", headers=h)
    assert r.status_code == 200, r.text
    return str(r.json()["markdown"])


async def proposals(
    client: AsyncTestClient[Any], h: dict[str, str], document_id: str
) -> list[dict[str, Any]]:
    r = await client.get(f"{API}/kb/documents/{document_id}/proposals", headers=h)
    assert r.status_code == 200, r.text
    return list(r.json())


async def pending(client: AsyncTestClient[Any], h: dict[str, str], document_id: str) -> list[dict[str, Any]]:
    return [p for p in await proposals(client, h, document_id) if p["status"] == "pending"]


async def assert_unchanged(client: AsyncTestClient[Any], h: dict[str, str], document_id: str) -> None:
    md = await markdown(client, h, document_id)
    assert ORIGINAL in md and CHANGED not in md, md


async def assert_changed(client: AsyncTestClient[Any], h: dict[str, str], document_id: str) -> None:
    md = await markdown(client, h, document_id)
    assert CHANGED in md and ORIGINAL not in md, md


def assert_applied(proposal: dict[str, Any]) -> None:
    assert proposal["status"] in APPLIED, proposal
    assert proposal["applied_version_id"] is not None, proposal
    assert proposal["can_apply"] is False, proposal


# ------------------------------------------------------------------ API: the `apply` flag


@pytest.mark.parametrize("agent", [False, True], ids=["user", "agent"])
async def test_apply_true_with_approve_level_applies_in_the_same_request(
    client: AsyncTestClient[Any], fake_collab: FakeCollab, agent: bool
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)
    headers = {**org.h, AGENT_HEADER: "1"} if agent else org.h

    r = await client.post(f"{API}/kb/documents/{doc_id}/proposals", json=edit_body(True), headers=headers)

    assert r.status_code == 201, r.text
    created = r.json()
    assert_applied(created)
    await assert_changed(client, org.h, doc_id)
    stored = await client.get(f"{API}/kb/proposals/{created['id']}", headers=org.h)
    assert stored.status_code == 200, stored.text
    assert_applied(stored.json())
    assert await pending(client, org.h, doc_id) == []


async def test_apply_true_applies_every_operation(
    client: AsyncTestClient[Any], fake_collab: FakeCollab
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)
    body = {
        "summary": "Переписать раздел",
        "apply": True,
        "operations": [
            {"op": "replace", "block_id": "b2", "markdown": CHANGED},
            {
                "op": "insert_after",
                "block_id": "b2",
                "markdown": "Перенос отпуска согласуется с руководителем.",
            },
            {"op": "delete", "block_id": "b1"},
        ],
    }

    r = await client.post(f"{API}/kb/documents/{doc_id}/proposals", json=body, headers=org.h)

    assert r.status_code == 201, r.text
    assert r.json()["status"] == "applied", r.json()
    assert_applied(r.json())
    md = await markdown(client, org.h, doc_id)
    assert CHANGED in md and "Перенос отпуска согласуется с руководителем." in md, md
    assert "Отпуск 28 дней." not in md and ORIGINAL not in md, md


@pytest.mark.parametrize("agent", [False, True], ids=["user", "agent"])
async def test_apply_true_without_approve_level_creates_a_pending_proposal(
    client: AsyncTestClient[Any], fake_collab: FakeCollab, agent: bool
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    doc_id = await vacation_page(client, org)
    headers = {**emp_h, AGENT_HEADER: "1"} if agent else emp_h

    r = await client.post(f"{API}/kb/documents/{doc_id}/proposals", json=edit_body(True), headers=headers)

    assert r.status_code == 201, r.text
    created = r.json()
    assert created["status"] == "pending", created
    assert created["applied_version_id"] is None, created
    assert created["can_apply"] is False, created
    await assert_unchanged(client, org.h, doc_id)
    waiting = await pending(client, org.h, doc_id)
    assert [p["id"] for p in waiting] == [created["id"]]
    assert waiting[0]["can_apply"] is True


@pytest.mark.parametrize("apply", [None, False], ids=["omitted", "false"])
async def test_without_apply_the_proposal_waits_for_approval(
    client: AsyncTestClient[Any], fake_collab: FakeCollab, apply: bool | None
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)

    r = await client.post(f"{API}/kb/documents/{doc_id}/proposals", json=edit_body(apply), headers=org.h)

    assert r.status_code == 201, r.text
    created = r.json()
    assert created["status"] == "pending", created
    assert created["applied_version_id"] is None, created
    assert created["can_apply"] is True, created
    await assert_unchanged(client, org.h, doc_id)
    assert [p["id"] for p in await pending(client, org.h, doc_id)] == [created["id"]]

    applied = await client.post(f"{API}/kb/proposals/{created['id']}/apply", json={}, headers=org.h)
    assert applied.status_code == 200, applied.text
    await assert_changed(client, org.h, doc_id)


# ------------------------------------------------------------------ agent: permission modes


def agent_edit(document_id: str) -> ToolCall:
    return api("POST", f"/kb/documents/{document_id}/proposals", body=edit_body(True))


async def get_run(client: AsyncTestClient[Any], h: dict[str, str], run_id: str) -> dict[str, Any]:
    r = await client.get(f"/api/v1/ai/runs/{run_id}", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def tool_result(run: dict[str, Any], tool_call: ToolCall) -> tuple[Any, bool]:
    message = next(m for m in run["messages"] if m["role"] == "tool" and m["tool_call_id"] == tool_call.id)
    return json.loads(message["content"]), message["is_error"]


async def ask_agent_to_edit(
    client: AsyncTestClient[Any], h: dict[str, str], mode: str, document_id: str
) -> str:
    conv = await start_conversation(client, h, permission_mode=mode)
    assert conv["permission_mode"] == mode
    posted = await send(
        client, h, conv["id"], f"На странице {document_id} замени «2 недели» на «3 недели» во втором абзаце"
    )
    assert posted.status_code == 202, posted.text
    return str(posted.json()["run"]["id"])


async def test_default_mode_applies_the_edit_after_the_single_confirmation(
    client: AsyncTestClient[Any], app: Any, fake_collab: FakeCollab
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)
    run_id = await ask_agent_to_edit(client, org.h, "default", doc_id)
    edit = agent_edit(doc_id)
    llm = ScriptedLLM(tools(edit), say("Готово"))

    await run_agent(app, llm)
    run = await get_run(client, org.h, run_id)
    assert run["status"] == "awaiting_confirmation", run
    assert run["pending_action"]["method"] == "POST"
    assert run["pending_action"]["path"].rstrip("/").endswith(f"/kb/documents/{doc_id}/proposals")
    await assert_unchanged(client, org.h, doc_id)

    confirmed = await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=org.h)
    assert confirmed.status_code == 200, confirmed.text
    await run_agent(app, llm)

    run = await get_run(client, org.h, run_id)
    assert run["status"] == "completed", run
    assert run["pending_action"] is None
    result, is_error = tool_result(run, edit)
    assert is_error is False and result["status"] == 201, result
    assert_applied(result["body"])
    await assert_changed(client, org.h, doc_id)
    assert await pending(client, org.h, doc_id) == []


async def test_auto_mode_applies_the_edit_without_confirmation(
    client: AsyncTestClient[Any], app: Any, fake_collab: FakeCollab
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)
    run_id = await ask_agent_to_edit(client, org.h, "auto", doc_id)
    edit = agent_edit(doc_id)

    await run_agent(app, ScriptedLLM(tools(edit), say("Готово")))

    run = await get_run(client, org.h, run_id)
    assert run["status"] == "completed", run
    assert run["pending_action"] is None
    result, _ = tool_result(run, edit)
    assert result["status"] == 201, result
    assert_applied(result["body"])
    await assert_changed(client, org.h, doc_id)
    assert await pending(client, org.h, doc_id) == []


async def test_plan_mode_does_not_write(
    client: AsyncTestClient[Any], app: Any, fake_collab: FakeCollab
) -> None:
    org = await register(client)
    doc_id = await vacation_page(client, org)
    run_id = await ask_agent_to_edit(client, org.h, "plan", doc_id)
    edit = agent_edit(doc_id)

    await run_agent(app, ScriptedLLM(tools(edit), say("Сначала план")))

    run = await get_run(client, org.h, run_id)
    assert run["status"] == "completed", run
    result, is_error = tool_result(run, edit)
    assert result["status"] == "blocked_by_plan_mode" and is_error is True, result
    await assert_unchanged(client, org.h, doc_id)
    assert await proposals(client, org.h, doc_id) == []


async def test_default_mode_without_approve_level_leaves_a_pending_proposal(
    client: AsyncTestClient[Any], app: Any, fake_collab: FakeCollab
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    doc_id = await vacation_page(client, org)
    run_id = await ask_agent_to_edit(client, emp_h, "default", doc_id)
    edit = agent_edit(doc_id)
    llm = ScriptedLLM(tools(edit), say("Предложение отправлено"))

    await run_agent(app, llm)
    assert (await get_run(client, emp_h, run_id))["status"] == "awaiting_confirmation"
    confirmed = await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=emp_h)
    assert confirmed.status_code == 200, confirmed.text
    await run_agent(app, llm)

    run = await get_run(client, emp_h, run_id)
    assert run["status"] == "completed", run
    result, is_error = tool_result(run, edit)
    assert is_error is False and result["status"] == 201, result
    assert result["body"]["status"] == "pending", result
    await assert_unchanged(client, org.h, doc_id)
    waiting = await pending(client, org.h, doc_id)
    assert [p["id"] for p in waiting] == [result["body"]["id"]]
    assert waiting[0]["can_apply"] is True
