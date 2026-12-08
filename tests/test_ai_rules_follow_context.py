"""Knowledge-base agent rules follow the spaces the agent works with, so it cannot break a rule it never saw.

Requirement (user): rules written by users must be enforced so the system does not break them; today they never get
into the model context unless the model reads the rules page itself (example: a rule "do not show uuid" on the
"AI rules" page of a project knowledge base, learned only after reading that page through the API). Personal rules
must always be in the context. The model must not get a rule only after it has already done a forbidden action.

Agreed contract ("rules" = the `agent_rules` page of a knowledge-base space):
1. Rules of a space the agent touches through the API (the space, its document, the project or department owning it,
   referenced by id in the path or body) are in the system prompt from the next model request, without page context.
2. A changing action (non-GET call_api, attachment upload, memory update proposal) on a space whose non-empty rules
   are not yet in context is not executed; the rules join the next request; repeating the call executes it.
   A changing action in a space without rules executes at once.
3. GET calls execute at once; the space rules are in the next request.
4. Rules of spaces touched earlier in a conversation are in context from the first request of its later runs.
5. Personal rules are in the context of every run.
6. A space the user has no access to contributes no rules.
7. Listing and search requests bring no rules in.
8. There is no limit on the number of touched spaces.
"""

import copy
import json
from collections.abc import Awaitable, Callable

import pytest
from litestar import Litestar

from app.db.session import get_sessionmaker
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.llm import Delta, LLMResult, ToolCall
from app.domains.kb.indexer import drain
from tests.ai_worker_process import Client
from tests.conftest import Org, register
from tests.test_ai_agent import (
    PNG,
    VISION_MODEL,
    ScriptedLLM,
    api,
    call,
    run_agent,
    say,
    send,
    start_conversation,
    tools,
)
from tests.test_kb_agent_memory import rules_page, rules_with_text, space_id_of
from tests.test_knowledge_base import API, collab_secret, page, paragraph, space, store

__all__ = ["collab_secret"]

OnDelta = Callable[[Delta], Awaitable[None]]
SUCCESS = {200, 201}


class RecordingLLM(ScriptedLLM):
    """ScriptedLLM that keeps a copy of every request as it was sent, not the later mutated history."""

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        on_delta: OnDelta | None = None,
    ) -> LLMResult:
        snapshot = copy.deepcopy(messages)
        result = await super().complete(model=model, messages=messages, tools=tools, on_delta=on_delta)
        self.requests[-1]["messages"] = snapshot
        return result


def system_text(llm: ScriptedLLM, index: int) -> str:
    return "\n".join(str(m["content"]) for m in llm.requests[index]["messages"] if m["role"] == "system")


def tool_texts(llm: ScriptedLLM) -> str:
    return "\n".join(str(m["content"]) for r in llm.requests for m in r["messages"] if m["role"] == "tool")


def tool_result(llm: ScriptedLLM, tool_call: ToolCall) -> str:
    for request in llm.requests:
        for message in request["messages"]:
            if message["role"] == "tool" and message.get("tool_call_id") == tool_call.id:
                return str(message["content"])
    raise AssertionError(f"no result for {tool_call.name} {tool_call.arguments}")


def result_json(llm: ScriptedLLM, tool_call: ToolCall) -> dict[str, object]:
    try:
        parsed = json.loads(tool_result(llm, tool_call))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def status_of(llm: ScriptedLLM, tool_call: ToolCall) -> object:
    return result_json(llm, tool_call).get("status")


def repeat(tool_call: ToolCall) -> ToolCall:
    return call(tool_call.name, **json.loads(tool_call.arguments))


async def converse(
    client: Client,
    app: Litestar,
    h: dict[str, str],
    llm: ScriptedLLM,
    *,
    conversation_id: str | None = None,
    page_context: dict[str, str] | None = None,
) -> str:
    if conversation_id is None:
        conversation_id = str((await start_conversation(client, h, permission_mode="auto"))["id"])
    extra = {} if page_context is None else {"page_context": page_context}
    posted = await send(client, h, conversation_id, "Помоги с задачей", **extra)
    assert posted.status_code == 202, posted.text
    await run_agent(app, llm)
    run = await client.get(f"{API}/ai/runs/{posted.json()['run']['id']}", headers=h)
    assert run.status_code == 200, run.text
    assert run.json()["status"] == "completed", run.json()
    return conversation_id


async def titles_in_space(client: Client, h: dict[str, str], space_id: str) -> list[str]:
    r = await client.get(f"{API}/kb/spaces/{space_id}/tree", headers=h)
    assert r.status_code == 200, r.text
    return [str(t["title"]) for t in r.json()]


async def new_project(client: Client, org: Org, name: str) -> dict[str, str]:
    r = await client.post(f"{API}/projects", headers=org.h, json={"name": name})
    assert r.status_code == 201, r.text
    body: dict[str, str] = r.json()
    return body


# ------------------------------------------------------------------ 1, 3: reads bring rules in


READ_TARGETS = ["space", "space_tree", "document", "project", "department"]


@pytest.mark.parametrize("target", READ_TARGETS)
async def test_read_call_brings_the_rules_of_the_referenced_space_into_the_next_request(
    client: Client, app: Litestar, target: str
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Регламент")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    project = await new_project(client, org, "Онбординг")
    await rules_with_text(client, org.h, project["knowledge_space_id"], "PROJECT-RULE не показывай uuid.")
    department = await org.department("Продажи")
    await rules_with_text(client, org.h, department["knowledge_space_id"], "DEPT-RULE не показывай uuid.")

    paths = {
        "space": (f"/kb/spaces/{company['id']}", "SPACE-RULE"),
        "space_tree": (f"/kb/spaces/{company['id']}/tree", "SPACE-RULE"),
        "document": (f"/kb/documents/{doc['id']}", "SPACE-RULE"),
        "project": (f"/projects/{project['id']}", "PROJECT-RULE"),
        "department": (f"/departments/{department['id']}", "DEPT-RULE"),
    }
    path, marker = paths[target]
    read = api("GET", path)
    llm = RecordingLLM(tools(read), say("Готово"))
    await converse(client, app, org.h, llm)

    assert status_of(llm, read) == 200, tool_result(llm, read)
    assert marker not in system_text(llm, 0)
    assert marker in system_text(llm, 1)
    assert marker not in tool_texts(llm)
    for other in {"SPACE-RULE", "PROJECT-RULE", "DEPT-RULE"} - {marker}:
        assert other not in system_text(llm, 1), other


# ------------------------------------------------------------------ 2: changes wait for unseen rules


CHANGE_TARGETS = ["space", "project", "department", "body"]


@pytest.mark.parametrize("target", CHANGE_TARGETS)
async def test_change_in_a_space_with_unseen_rules_runs_only_after_the_rules_are_in_context(
    client: Client, app: Litestar, target: str
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    project = await new_project(client, org, "Онбординг")
    department = await org.department("Продажи")
    rules_of = {
        "space": company["id"],
        "body": company["id"],
        "project": project["knowledge_space_id"],
        "department": department["knowledge_space_id"],
    }
    await rules_with_text(client, org.h, rules_of[target], "TARGET-RULE не показывай uuid.")
    personal_doc = await page(org, await space_id_of(client, org.h, "personal"), "Черновик")

    changes = {
        "space": api("POST", f"/kb/spaces/{company['id']}/documents", body={"title": "Новая страница"}),
        "project": api("POST", f"/projects/{project['id']}/tasks", body={"title": "Новая задача"}),
        "department": api("PATCH", f"/departments/{department['id']}", body={"name": "Продажи и маркетинг"}),
        "body": api(
            "POST",
            f"/kb/documents/{personal_doc['id']}/transfer",
            body={"space_id": company["id"], "parent_id": None},
        ),
    }
    first = changes[target]
    second = repeat(first)
    llm = RecordingLLM(tools(first), tools(second), say("Готово"))
    await converse(client, app, org.h, llm)

    assert "TARGET-RULE" not in system_text(llm, 0)
    assert "TARGET-RULE" in system_text(llm, 1)
    assert status_of(llm, first) not in SUCCESS, tool_result(llm, first)
    assert status_of(llm, second) in SUCCESS, tool_result(llm, second)

    if target == "space":
        assert (await titles_in_space(client, org.h, company["id"])).count("Новая страница") == 1
    elif target == "project":
        listed = await client.get(f"{API}/projects/{project['id']}/tasks", headers=org.h)
        assert [t["title"] for t in listed.json()].count("Новая задача") == 1, listed.text
    elif target == "department":
        got = await client.get(f"{API}/departments/{department['id']}", headers=org.h)
        assert got.json()["name"] == "Продажи и маркетинг", got.text
    else:
        got = await client.get(f"{API}/kb/documents/{personal_doc['id']}", headers=org.h)
        assert got.json()["space_id"] == company["id"], got.text


@pytest.mark.parametrize("rules", ["no_rules_page", "empty_rules_page"])
async def test_change_in_a_space_without_rules_runs_at_once(
    client: Client, app: Litestar, rules: str
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    if rules == "empty_rules_page":
        await rules_page(client, org.h, company["id"])
    create = api("POST", f"/kb/spaces/{company['id']}/documents", body={"title": "Новая страница"})
    llm = RecordingLLM(tools(create), say("Готово"))
    await converse(client, app, org.h, llm)

    assert status_of(llm, create) == 201, tool_result(llm, create)
    assert await titles_in_space(client, org.h, company["id"]) == ["Новая страница"]


@pytest.mark.parametrize("how", ["read_before", "page_context"])
async def test_change_runs_at_once_when_the_space_rules_are_already_in_context(
    client: Client, app: Litestar, how: str
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Регламент")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    create = api("POST", f"/kb/spaces/{company['id']}/documents", body={"title": "Новая страница"})
    if how == "read_before":
        llm = RecordingLLM(tools(api("GET", f"/kb/spaces/{company['id']}")), tools(create), say("Готово"))
        await converse(client, app, org.h, llm)
    else:
        llm = RecordingLLM(tools(create), say("Готово"))
        context = {"kind": "kb_document", "kb_document_id": doc["id"]}
        await converse(client, app, org.h, llm, page_context=context)

    assert status_of(llm, create) == 201, tool_result(llm, create)
    assert (await titles_in_space(client, org.h, company["id"])).count("Новая страница") == 1


async def test_attachment_upload_into_a_space_with_unseen_rules_runs_only_after_the_rules_are_in_context(
    client: Client, app: Litestar
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Регламент")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    conversation = await start_conversation(client, org.h, model=VISION_MODEL, permission_mode="auto")
    posted = await client.post(
        f"{API}/ai/conversations/{conversation['id']}/messages",
        data={"content": "Вставь картинку на страницу"},
        files=[("files", ("pic.png", PNG, "image/png"))],
        headers=org.h,
    )
    assert posted.status_code == 202, posted.text
    attachment_id = posted.json()["message"]["attachments"][0]["id"]
    first = call("upload_attachment", attachment_id=attachment_id, path=f"/kb/documents/{doc['id']}/files")
    second = repeat(first)
    llm = RecordingLLM(tools(first), tools(second), say("Готово"))
    await run_agent(app, llm)

    assert "SPACE-RULE" not in system_text(llm, 0)
    assert "SPACE-RULE" in system_text(llm, 1)
    assert status_of(llm, first) not in SUCCESS, tool_result(llm, first)
    assert status_of(llm, second) in SUCCESS, tool_result(llm, second)


async def test_memory_update_proposal_for_a_space_with_unseen_rules_waits_for_the_rules(
    client: Client, app: Litestar
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    rules_id = await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    update = {
        "space_id": company["id"],
        "target_id": rules_id,
        "title": None,
        "summary": None,
        "markdown": "SPACE-RULE не показывай uuid.\n\nПиши сроки задач.",
        "reason": "Пользователь просил указывать сроки",
    }
    first = call("propose_memory_update", **update)
    second = repeat(first)
    llm = RecordingLLM(tools(first), tools(second), say("Готово"))
    await converse(client, app, org.h, llm)

    assert "SPACE-RULE" not in system_text(llm, 0)
    assert "SPACE-RULE" in system_text(llm, 1)
    assert "proposal_id" not in result_json(llm, first), tool_result(llm, first)
    assert "proposal_id" in result_json(llm, second), tool_result(llm, second)
    listed = await client.get(f"{API}/kb/documents/{rules_id}/proposals", headers=org.h)
    assert listed.status_code == 200, listed.text
    assert [p["id"] for p in listed.json()] == [result_json(llm, second)["proposal_id"]]


# ------------------------------------------------------------------ 4: rules stay for the conversation


async def test_rules_of_spaces_touched_earlier_are_in_later_runs_of_the_same_conversation(
    client: Client, app: Litestar
) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    first = RecordingLLM(tools(api("GET", f"/kb/spaces/{company['id']}")), say("Готово"))
    conversation_id = await converse(client, app, org.h, first)
    assert "SPACE-RULE" in system_text(first, 1)

    later = RecordingLLM(say("Готово"))
    await converse(client, app, org.h, later, conversation_id=conversation_id)
    assert "SPACE-RULE" in system_text(later, 0)

    other = RecordingLLM(say("Готово"))
    await converse(client, app, org.h, other)
    assert "SPACE-RULE" not in system_text(other, 0)


# ------------------------------------------------------------------ 5: personal rules always


async def test_personal_rules_are_in_every_request_of_every_run(client: Client, app: Litestar) -> None:
    org = await register(client)
    emp, emp_h = await org.employee("emp@example.com")
    await rules_with_text(
        client, emp_h, await space_id_of(client, emp_h, "personal"), "MY-RULE отвечай списком."
    )
    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Регламент")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    created = await client.post(
        f"{API}/projects", headers=org.h, json={"name": "Онбординг", "manager_id": emp["id"]}
    )
    assert created.status_code == 201, created.text
    project = created.json()

    plain = RecordingLLM(say("Готово"))
    conversation_id = await converse(client, app, emp_h, plain)
    touching = RecordingLLM(
        tools(api("GET", f"/kb/spaces/{company['id']}")),
        tools(api("POST", f"/kb/spaces/{company['id']}/documents", body={"title": "x"})),
        say("Готово"),
    )
    await converse(client, app, emp_h, touching, conversation_id=conversation_id)
    in_document = RecordingLLM(say("Готово"))
    await converse(
        client, app, emp_h, in_document, page_context={"kind": "kb_document", "kb_document_id": doc["id"]}
    )
    in_project = RecordingLLM(say("Готово"))
    await converse(
        client, app, emp_h, in_project, page_context={"kind": "project_tasks", "project_id": project["id"]}
    )

    for llm in (plain, touching, in_document, in_project):
        for index in range(len(llm.requests)):
            assert "MY-RULE" in system_text(llm, index), index


# ------------------------------------------------------------------ 6: no access, no rules


async def test_spaces_without_access_contribute_no_rules(client: Client, app: Litestar) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    closed = await space(org, "Закрытая", "restricted")
    closed_doc = await page(org, closed["id"], "Секрет")
    await rules_with_text(client, org.h, closed["id"], "CLOSED-RULE тайное правило.")
    colleague_sid = await space_id_of(client, colleague_h, "personal")
    await rules_with_text(client, colleague_h, colleague_sid, "PEER-RULE секрет коллеги.")
    project = await new_project(client, org, "Чужой проект")
    await rules_with_text(client, org.h, project["knowledge_space_id"], "PROJECT-RULE чужой проект.")

    calls = [
        api("GET", f"/kb/spaces/{closed['id']}"),
        api("GET", f"/kb/documents/{closed_doc['id']}"),
        api("GET", f"/kb/spaces/{colleague_sid}"),
        api("GET", f"/kb/spaces/{project['knowledge_space_id']}"),
        api("POST", f"/kb/spaces/{closed['id']}/documents", body={"title": "Взлом"}),
    ]
    llm = RecordingLLM(tools(*calls), say("Готово"))
    await converse(client, app, emp_h, llm)

    for tool_call in calls:
        assert status_of(llm, tool_call) in {403, 404}, tool_result(llm, tool_call)
    for index in range(len(llm.requests)):
        for marker in ("CLOSED-RULE", "PEER-RULE", "PROJECT-RULE"):
            assert marker not in system_text(llm, index), (index, marker)


# ------------------------------------------------------------------ 7: listing and search


async def test_listing_and_search_bring_no_rules(client: Client, app: Litestar) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Маяк обычный")
    await store(client, doc["id"], [paragraph("Маяк светит кораблям.", id="p1")], checkpoint=True)
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE не показывай uuid.")
    await drain(get_sessionmaker())

    calls = [
        api("GET", "/kb/spaces"),
        api("GET", "/kb/find", query={"q": "Маяк"}),
        api("GET", "/kb/documents/find", query={"q": "Маяк"}),
        api("GET", "/kb/search", query={"q": "маяк"}),
        api("GET", "/search", query={"q": "маяк"}),
    ]
    llm = RecordingLLM(tools(*calls), say("Готово"))
    await converse(client, app, org.h, llm)

    assert "SPACE-RULE" not in system_text(llm, 1)
    later = RecordingLLM(say("Готово"))
    await converse(client, app, org.h, later)
    assert "SPACE-RULE" not in system_text(later, 0)


# ------------------------------------------------------------------ 8: no limit on touched spaces


async def test_rules_of_many_touched_spaces_are_all_kept(client: Client, app: Litestar) -> None:
    org = await register(client)
    markers: list[str] = []
    reads: list[ToolCall] = []
    for number in range(20):
        created = await space(org, f"Пространство {number}")
        marker = f"RULE-{number:02d}-MARK"
        await rules_with_text(client, org.h, created["id"], f"{marker} правило пространства.")
        markers.append(marker)
        reads.append(api("GET", f"/kb/spaces/{created['id']}"))

    batches = [reads[i : i + 5] for i in range(0, len(reads), 5)]
    llm = RecordingLLM(*(tools(*batch) for batch in batches), say("Готово"))
    conversation_id = await converse(client, app, org.h, llm)
    final = system_text(llm, len(batches))
    assert [m for m in markers if m not in final] == []

    later = RecordingLLM(say("Готово"))
    await converse(client, app, org.h, later, conversation_id=conversation_id)
    assert [m for m in markers if m not in system_text(later, 0)] == []
