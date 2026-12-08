"""Agent rules and skills kept in knowledge bases, and the agent that updates them by itself.

Requirements (user): every knowledge base holds readable files of skills and rules; the private space has rules and
skills applied only to the owner's agents; agents update rules and skills without human confirmation (background
analysis of a user's dialogs for personal rules, of project and department dialogs for their rules); after a task the
agent may offer the user to update rules or skills. Decisions: project/department rules learn only from dialogs held
in that context, personal dialogs feed only personal rules; organization-level rules and skills exist and are also
auto-updated.
"""

import asyncio
import json

import pytest
from litestar import Litestar

from app.db.session import get_sessionmaker
from app.domains.kb.indexer import drain
from tests.ai_worker_process import Client, Workers
from tests.conftest import Org, register
from tests.fake_openai_provider import FakeProvider, Reply
from tests.test_ai_agent import ScriptedLLM, call, run_agent, say, send, start_conversation, tools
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

APPLIED = {"applied", "partially_applied"}
STARTUP = 30.0
ANALYSIS = 120.0


async def agent_view(client: Client, h: dict[str, str], space_id: str) -> dict[str, object]:
    r = await client.get(f"{API}/kb/spaces/{space_id}/agent", headers=h)
    assert r.status_code == 200, r.text
    body: dict[str, object] = r.json()
    return body


async def rules_page(client: Client, h: dict[str, str], space_id: str) -> dict[str, object]:
    r = await client.post(f"{API}/kb/spaces/{space_id}/agent/rules", headers=h)
    assert r.status_code == 200, r.text
    body: dict[str, object] = r.json()
    return body


async def rules_with_text(client: Client, h: dict[str, str], space_id: str, text: str) -> str:
    rules = await rules_page(client, h, space_id)
    await store(client, str(rules["id"]), [paragraph(text, id="r1")], checkpoint=True)
    return str(rules["id"])


async def skill(
    client: Client, h: dict[str, str], space_id: str, title: str, summary: str, markdown: str
) -> dict[str, object]:
    r = await client.post(
        f"{API}/kb/spaces/{space_id}/agent/skills",
        json={"title": title, "summary": summary, "markdown": markdown},
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    body: dict[str, object] = r.json()
    return body


async def space_id_of(client: Client, h: dict[str, str], path: str) -> str:
    r = await client.get(f"{API}/kb/{path}", headers=h)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def markdown(client: Client, h: dict[str, str], document_id: str) -> str:
    r = await client.get(f"{API}/kb/documents/{document_id}/markdown", headers=h)
    assert r.status_code == 200, r.text
    return str(r.json()["markdown"])


async def version_count(client: Client, h: dict[str, str], document_id: str) -> int:
    r = await client.get(f"{API}/kb/documents/{document_id}/versions", headers=h)
    assert r.status_code == 200, r.text
    return len(r.json())


def system_prompt(llm: ScriptedLLM, index: int = 0) -> str:
    messages = llm.requests[index]["messages"]
    return "\n".join(str(m["content"]) for m in messages if m["role"] == "system")


def tool_results(llm: ScriptedLLM, index: int) -> list[str]:
    return [str(m["content"]) for m in llm.requests[index]["messages"] if m["role"] == "tool"]


async def agent_run(
    client: Client,
    app: Litestar,
    h: dict[str, str],
    llm: ScriptedLLM,
    page_context: dict[str, str] | None = None,
) -> str:
    conversation = await start_conversation(client, h, permission_mode="auto")
    extra = {} if page_context is None else {"page_context": page_context}
    posted = await send(client, h, conversation["id"], "Помоги с задачей", **extra)
    assert posted.status_code == 202, posted.text
    await run_agent(app, llm)
    return str(conversation["id"])


# ------------------------------------------------------------------ rules and skills in every knowledge base


async def test_every_space_has_one_rules_page_and_skills_readable_by_its_viewers(client: Client) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    company = await space(org, "Компания")
    closed = await space(org, "Закрытая", "restricted")
    assert await agent_view(client, emp_h, company["id"]) == {"rules": None, "skills": []}

    assert (
        await client.post(f"{API}/kb/spaces/{company['id']}/agent/rules", headers=emp_h)
    ).status_code == 403
    rules = await rules_page(client, org.h, company["id"])
    assert rules["kind"] == "agent_rules" and rules["space_id"] == company["id"]
    assert (await rules_page(client, org.h, company["id"]))["id"] == rules["id"]

    body = {
        "title": "Недельный отчёт",
        "summary": "Когда просят отчёт за неделю",
        "markdown": "1. Собери задачи",
    }
    denied = await client.post(f"{API}/kb/spaces/{company['id']}/agent/skills", json=body, headers=emp_h)
    assert denied.status_code == 403
    created = await skill(client, org.h, company["id"], body["title"], body["summary"], body["markdown"])
    assert created["kind"] == "agent_skill" and created["summary"] == "Когда просят отчёт за неделю"
    assert "Собери задачи" in await markdown(client, emp_h, str(created["id"]))

    view = (await client.get(f"{API}/kb/spaces/{company['id']}/agent", headers=emp_h)).json()
    assert view["rules"]["id"] == rules["id"] and view["rules"]["kind"] == "agent_rules"
    assert view["rules"]["updated_by_ai"] is False
    assert [(s["id"], s["kind"], s["title"], s["summary"]) for s in view["skills"]] == [
        (created["id"], "agent_skill", "Недельный отчёт", "Когда просят отчёт за неделю")
    ]
    assert isinstance(view["skills"][0]["capabilities"], list) and view["skills"][0]["updated_at"]

    patched = await client.patch(
        f"{API}/kb/documents/{created['id']}",
        json={"title": "Недельный отчёт", "summary": "Когда просят сводку по неделе"},
        headers=org.h,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["summary"] == "Когда просят сводку по неделе"
    view = (await client.get(f"{API}/kb/spaces/{company['id']}/agent", headers=emp_h)).json()
    assert view["skills"][0]["summary"] == "Когда просят сводку по неделе"

    regular = await page(org, company["id"], "Обычная страница")
    assert regular["kind"] == "page" and regular["summary"] is None
    assert (await client.get(f"{API}/kb/spaces/{closed['id']}/agent", headers=emp_h)).status_code == 404


async def test_organization_space_holds_org_rules_that_only_admins_write(client: Client) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    org_space = await client.get(f"{API}/kb/organization", headers=emp_h)
    assert org_space.status_code == 200, org_space.text
    assert org_space.json()["kind"] == "organization"
    sid = org_space.json()["id"]
    assert await space_id_of(client, org.h, "organization") == sid

    assert (await client.post(f"{API}/kb/spaces/{sid}/agent/rules", headers=emp_h)).status_code == 403
    denied = await client.post(
        f"{API}/kb/spaces/{sid}/agent/skills", json={"title": "x", "summary": "y"}, headers=emp_h
    )
    assert denied.status_code == 403
    rules = await rules_page(client, org.h, sid)
    added = await skill(
        client, org.h, sid, "Приветствие клиента", "Когда пишут новому клиенту", "Будь вежлив"
    )
    view = (await client.get(f"{API}/kb/spaces/{sid}/agent", headers=emp_h)).json()
    assert view["rules"]["id"] == rules["id"]
    assert [s["id"] for s in view["skills"]] == [added["id"]]
    for h in (emp_h, org.h):
        listed = (await client.get(f"{API}/kb/spaces", headers=h)).json()
        assert [(s["id"], s["kind"]) for s in listed if s["kind"] == "organization"] == [
            (sid, "organization")
        ]


async def test_department_members_see_the_department_knowledge_with_rules_and_skills(client: Client) -> None:
    org = await register(client)
    sales = await org.department("Продажи")
    emea = await org.department("Европа", sales["id"])
    _, direct_h = await org.employee("direct@example.com", department_id=sales["id"])
    _, nested_h = await org.employee("nested@example.com", department_id=emea["id"])
    _, outsider_h = await org.employee("outsider@example.com")
    sid = sales["knowledge_space_id"]
    regular = await page(org, sid, "Скрипт звонка")
    rules = await rules_with_text(client, org.h, sid, "DEPT-RULE цены в рублях.")
    added = await skill(client, org.h, sid, "Холодный звонок", "Когда звонят новому клиенту", "Представься")

    for h in (direct_h, nested_h):
        got = await client.get(f"{API}/kb/spaces/{sid}", headers=h)
        assert got.status_code == 200, got.text
        assert "read" in got.json()["capabilities"] and "write" not in got.json()["capabilities"]
        assert sid in {s["id"] for s in (await client.get(f"{API}/kb/spaces", headers=h)).json()}
        assert regular["id"] in {
            t["id"] for t in (await client.get(f"{API}/kb/spaces/{sid}/tree", headers=h)).json()
        }
        assert (await client.get(f"{API}/kb/documents/{regular['id']}", headers=h)).status_code == 200
        assert "DEPT-RULE" in await markdown(client, h, rules)
        view = await agent_view(client, h, sid)
        assert isinstance(view["rules"], dict) and view["rules"]["id"] == rules
        assert [s["id"] for s in view["skills"]] == [added["id"]]
        created = await client.post(f"{API}/kb/spaces/{sid}/documents", json={"title": "x"}, headers=h)
        assert created.status_code == 403
        assert (await client.post(f"{API}/kb/spaces/{sid}/agent/rules", headers=h)).status_code == 403

    assert (await client.get(f"{API}/kb/spaces/{sid}", headers=outsider_h)).status_code == 404
    assert (await client.get(f"{API}/kb/spaces/{sid}/agent", headers=outsider_h)).status_code == 404
    assert (await client.get(f"{API}/kb/documents/{rules}", headers=outsider_h)).status_code == 404


async def test_project_manager_has_responsible_rights_in_the_project_knowledge(client: Client) -> None:
    org = await register(client)
    manager, manager_h = await org.employee("pm@example.com")
    project = await client.post(
        f"{API}/projects", headers=org.h, json={"name": "Онбординг", "manager_id": manager["id"]}
    )
    assert project.status_code == 201, project.text
    sid = project.json()["knowledge_space_id"]
    got = await client.get(f"{API}/kb/spaces/{sid}", headers=manager_h)
    assert got.status_code == 200, got.text
    assert {"read", "write", "approve"} <= set(got.json()["capabilities"])
    assert (await page(org, sid, "План", h=manager_h))["space_id"] == sid
    rules = await rules_page(client, manager_h, sid)
    assert rules["kind"] == "agent_rules"
    await skill(client, manager_h, sid, "Ретро", "Когда проводят ретроспективу", "Что пошло хорошо")


async def test_personal_rules_and_skills_belong_to_the_owner_only(client: Client) -> None:
    org = await register(client)
    _, owner_h = await org.employee("owner@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    sid = await space_id_of(client, owner_h, "personal")
    rules = await rules_page(client, owner_h, sid)
    own_skill = await skill(client, owner_h, sid, "Мой стиль", "Когда пишу письма", "Коротко и по делу")
    view = await agent_view(client, owner_h, sid)
    assert view["rules"] is not None and len(view["skills"]) == 1
    for h in (org.h, colleague_h):
        assert (await client.get(f"{API}/kb/spaces/{sid}/agent", headers=h)).status_code == 404
        assert (await client.post(f"{API}/kb/spaces/{sid}/agent/rules", headers=h)).status_code == 404
        for doc_id in (rules["id"], own_skill["id"]):
            assert (await client.get(f"{API}/kb/documents/{doc_id}", headers=h)).status_code == 404


async def test_rules_and_skills_stay_out_of_tree_search_graph_and_find(client: Client) -> None:
    org = await register(client)
    company = await space(org, "Компания")
    regular = await page(org, company["id"], "Маяк обычный")
    await store(client, regular["id"], [paragraph("Маяк светит кораблям.", id="p1")], checkpoint=True)
    rules = await rules_page(client, org.h, company["id"])
    await store(client, str(rules["id"]), [paragraph("Маяк в правилах агента.", id="r1")], checkpoint=True)
    added = await skill(
        client, org.h, company["id"], "Маяк навык", "Когда спрашивают про маяк", "Маяк в навыке."
    )
    hidden = {str(rules["id"]), str(added["id"])}
    await drain(get_sessionmaker())

    tree = (await client.get(f"{API}/kb/spaces/{company['id']}/tree", headers=org.h)).json()
    assert {t["id"] for t in tree} == {regular["id"]}
    kb_hits = (await client.get(f"{API}/kb/search", params={"q": "маяк"}, headers=org.h)).json()
    assert {h["document_id"] for h in kb_hits} == {regular["id"]}
    hits = (await client.get(f"{API}/search", params={"q": "маяк"}, headers=org.h)).json()
    assert [h["url"] for h in hits if h["kind"] == "kb_page"] and all(
        not any(x in h["url"] for x in hidden) for h in hits
    )
    found = (await client.get(f"{API}/kb/find", params={"q": "Маяк"}, headers=org.h)).json()
    assert {f["id"] for f in found} == {regular["id"]}
    graph = (await client.get(f"{API}/kb/graph", params={"space_id": company["id"]}, headers=org.h)).json()
    assert not hidden & {n["id"] for n in graph["nodes"]}


# ------------------------------------------------------------------ what the agent receives


async def test_agent_prompt_carries_rules_of_the_applicable_spaces(client: Client, app: Litestar) -> None:
    org = await register(client)
    parent = await org.department("Продажи")
    child = await org.department("Регион", parent["id"])
    other = await org.department("Склад")
    _, emp_h = await org.employee("emp@example.com", department_id=child["id"])
    _, colleague_h = await org.employee("colleague@example.com", department_id=child["id"])

    org_sid = await space_id_of(client, org.h, "organization")
    await rules_with_text(client, org.h, org_sid, "ORG-RULE обращайся на вы.")
    await rules_with_text(client, org.h, parent["knowledge_space_id"], "PARENT-RULE цены в рублях.")
    await rules_with_text(client, org.h, child["knowledge_space_id"], "CHILD-RULE регион Урал.")
    await rules_with_text(client, org.h, other["knowledge_space_id"], "OTHER-RULE считай паллеты.")
    unrelated = await space(org, "Компания")
    await rules_with_text(client, org.h, unrelated["id"], "UNRELATED-RULE без контекста не нужен.")
    own_sid = await space_id_of(client, emp_h, "personal")
    await rules_with_text(client, emp_h, own_sid, "MY-RULE отвечай списком.")
    colleague_sid = await space_id_of(client, colleague_h, "personal")
    await rules_with_text(client, colleague_h, colleague_sid, "PEER-RULE секрет коллеги.")

    llm = ScriptedLLM(say("Готово"))
    await agent_run(client, app, emp_h, llm)
    prompt = system_prompt(llm)
    for expected in ("ORG-RULE", "PARENT-RULE", "CHILD-RULE", "MY-RULE"):
        assert expected in prompt, expected
    for absent in ("PEER-RULE", "OTHER-RULE", "UNRELATED-RULE"):
        assert absent not in prompt, absent

    llm = ScriptedLLM(say("Готово"))
    await agent_run(client, app, colleague_h, llm)
    prompt = system_prompt(llm)
    assert "PEER-RULE" in prompt and "MY-RULE" not in prompt


async def test_context_rules_reach_the_agent_only_in_that_context(client: Client, app: Litestar) -> None:
    org = await register(client)
    manager, manager_h = await org.employee("pm@example.com")
    project = await client.post(
        f"{API}/projects", headers=org.h, json={"name": "Онбординг", "manager_id": manager["id"]}
    )
    assert project.status_code == 201, project.text
    await rules_with_text(
        client, org.h, project.json()["knowledge_space_id"], "PROJECT-RULE задачи не длиннее недели."
    )

    llm = ScriptedLLM(say("Готово"))
    await agent_run(client, app, manager_h, llm)
    assert "PROJECT-RULE" not in system_prompt(llm)
    llm = ScriptedLLM(say("Готово"))
    context = {"kind": "project_tasks", "project_id": project.json()["id"]}
    await agent_run(client, app, manager_h, llm, page_context=context)
    assert "PROJECT-RULE" in system_prompt(llm)

    company = await space(org, "Компания")
    doc = await page(org, company["id"], "Регламент")
    await rules_with_text(client, org.h, company["id"], "SPACE-RULE ссылайся на регламент.")
    llm = ScriptedLLM(say("Готово"))
    await agent_run(client, app, manager_h, llm)
    assert "SPACE-RULE" not in system_prompt(llm)
    llm = ScriptedLLM(say("Готово"))
    await agent_run(
        client, app, manager_h, llm, page_context={"kind": "kb_document", "kb_document_id": doc["id"]}
    )
    prompt = system_prompt(llm)
    assert "SPACE-RULE" in prompt and "PROJECT-RULE" not in prompt


async def test_agent_sees_a_skills_index_and_loads_only_skills_it_may_view(
    client: Client, app: Litestar
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    own_sid = await space_id_of(client, emp_h, "personal")
    mine = await skill(
        client, emp_h, own_sid, "Недельный отчёт", "Когда просят отчёт за неделю", "SKILL-BODY собери задачи."
    )
    org_sid = await space_id_of(client, org.h, "organization")
    shared = await skill(
        client, org.h, org_sid, "Письмо клиенту", "Когда пишут клиенту", "ORG-SKILL-BODY будь вежлив."
    )
    colleague_sid = await space_id_of(client, colleague_h, "personal")
    foreign = await skill(
        client, colleague_h, colleague_sid, "Чужой навык", "Секретное описание", "FOREIGN-SKILL-BODY тайна."
    )

    llm = ScriptedLLM(
        tools(
            call("load_skill", skill_id=mine["id"]),
            call("load_skill", skill_id=shared["id"]),
            call("load_skill", skill_id=foreign["id"]),
        ),
        say("Готово"),
    )
    await agent_run(client, app, emp_h, llm)
    assert {"load_skill", "propose_memory_update"} <= set(llm.requests[0]["tools"])
    prompt = system_prompt(llm)
    for expected in (
        "Недельный отчёт",
        "Когда просят отчёт за неделю",
        "Письмо клиенту",
        "Когда пишут клиенту",
    ):
        assert expected in prompt, expected
    for absent in ("SKILL-BODY", "Чужой навык", "Секретное описание"):
        assert absent not in prompt, absent

    own_result, shared_result, foreign_result = tool_results(llm, 1)
    assert "SKILL-BODY собери задачи." in own_result
    assert "ORG-SKILL-BODY будь вежлив." in shared_result
    assert "error" in json.loads(foreign_result) and "FOREIGN-SKILL-BODY" not in foreign_result


@pytest.mark.parametrize("mode", ["default", "accept_edits", "plan", "auto"])
async def test_plan_mode_keeps_load_skill_but_offers_no_memory_updates(
    client: Client, app: Litestar, mode: str
) -> None:
    org = await register(client)
    conversation = await start_conversation(client, org.h, permission_mode=mode)
    posted = await send(client, org.h, conversation["id"], "Привет")
    assert posted.status_code == 202, posted.text
    llm = ScriptedLLM(say("Привет"))
    await run_agent(app, llm)
    offered = set(llm.requests[0]["tools"])
    assert "load_skill" in offered
    assert ("propose_memory_update" in offered) is (mode != "plan")


async def test_agent_proposal_to_update_rules_waits_for_the_user(
    client: Client, app: Litestar, fake_collab: FakeCollab
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    sid = await space_id_of(client, emp_h, "personal")
    rules_id = await rules_with_text(client, emp_h, sid, "Отвечай списком.")
    colleague_sid = await space_id_of(client, colleague_h, "personal")
    colleague_rules = await rules_with_text(client, colleague_h, colleague_sid, "Коллега любит таблицы.")
    update = {
        "space_id": sid,
        "target_id": rules_id,
        "title": None,
        "summary": None,
        "markdown": "Отвечай списком.\n\nВсегда указывай сроки задач.",
        "reason": "Пользователь дважды просил указывать сроки",
    }
    new_skill = {
        "space_id": sid,
        "target_id": None,
        "title": "Планирование спринта",
        "summary": "Когда просят разложить работу на спринт",
        "markdown": "1. Собери задачи\n2. Оцени сроки",
        "reason": "Повторяющаяся задача пользователя",
    }
    rejected_skill = {**new_skill, "title": "Ненужный навык", "summary": "Когда угодно"}
    intrusion = {**update, "space_id": colleague_sid, "target_id": colleague_rules, "markdown": "Взлом"}
    llm = ScriptedLLM(
        tools(
            call("propose_memory_update", **update),
            call("propose_memory_update", **new_skill),
            call("propose_memory_update", **intrusion),
            call("propose_memory_update", **rejected_skill),
        ),
        say("Предложил обновить правила."),
    )
    await agent_run(client, app, emp_h, llm)
    rules_result, skill_result, intrusion_result, rejected_result = (
        json.loads(r) for r in tool_results(llm, 1)
    )
    assert "error" in intrusion_result and "proposal_id" not in intrusion_result
    assert "Взлом" not in await markdown(client, colleague_h, colleague_rules)

    for result in (rules_result, skill_result, rejected_result):
        proposal = await client.get(f"{API}/kb/proposals/{result['proposal_id']}", headers=emp_h)
        assert proposal.status_code == 200, proposal.text
        assert proposal.json()["status"] == "pending"
    assert "сроки задач" not in await markdown(client, emp_h, rules_id)
    assert [s["title"] for s in (await agent_view(client, emp_h, sid))["skills"]] == []
    listed = (await client.get(f"{API}/kb/documents/{rules_id}/proposals", headers=emp_h)).json()
    assert rules_result["proposal_id"] in {p["id"] for p in listed}

    await agent_run(client, app, emp_h, ScriptedLLM(say("Ещё один ответ")))
    still = (await client.get(f"{API}/kb/proposals/{rules_result['proposal_id']}", headers=emp_h)).json()
    assert still["status"] == "pending"

    applied = await client.post(
        f"{API}/kb/proposals/{rules_result['proposal_id']}/apply", json={}, headers=emp_h
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] in APPLIED
    assert "Всегда указывай сроки задач." in await markdown(client, emp_h, rules_id)

    rejected = await client.post(f"{API}/kb/proposals/{rejected_result['proposal_id']}/reject", headers=emp_h)
    assert rejected.status_code == 200, rejected.text
    skill_applied = await client.post(
        f"{API}/kb/proposals/{skill_result['proposal_id']}/apply", json={}, headers=emp_h
    )
    assert skill_applied.status_code == 200, skill_applied.text
    assert skill_applied.json()["status"] in APPLIED
    skills = (await client.get(f"{API}/kb/spaces/{sid}/agent", headers=emp_h)).json()["skills"]
    assert [(s["title"], s["summary"]) for s in skills] == [
        ("Планирование спринта", "Когда просят разложить работу на спринт")
    ]
    assert "Оцени сроки" in await markdown(client, emp_h, skills[0]["id"])


# ------------------------------------------------------------------ background self-update


async def wait_updated_by_ai(client: Client, h: dict[str, str], space_id: str, max_wait: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while loop.time() < deadline:
        rules = (await agent_view(client, h, space_id))["rules"]
        if isinstance(rules, dict) and rules.get("updated_by_ai") is True:
            return True
        await asyncio.sleep(1)
    return False


async def shared_rules(client: Client, org: Org, space_ids: list[str]) -> dict[str, tuple[str, int]]:
    result: dict[str, tuple[str, int]] = {}
    for sid in space_ids:
        rules_id = await rules_with_text(client, org.h, sid, f"Исходное правило {sid[:8]}.")
        result[sid] = (rules_id, await version_count(client, org.h, rules_id))
    return result


LEARNED = "- Отвечать коротко и указывать сроки задач."


@pytest.fixture
def learning_provider(provider: FakeProvider) -> FakeProvider:
    provider.warmup_reply = Reply(text=LEARNED)
    provider.agent_replies = [Reply(text=LEARNED) for _ in range(20)]
    return provider


async def test_background_analysis_updates_only_personal_rules_from_personal_dialogs(
    client: Client, app: Litestar, learning_provider: FakeProvider, workers: Workers
) -> None:
    org = await register(client)
    department = await org.department("Продажи")
    _, emp_h = await org.employee("emp@example.com", department_id=department["id"])
    project = await client.post(f"{API}/projects", headers=org.h, json={"name": "Онбординг"})
    assert project.status_code == 201, project.text
    org_sid = await space_id_of(client, org.h, "organization")
    company = await space(org, "Компания")
    shared = await shared_rules(
        client,
        org,
        [org_sid, department["knowledge_space_id"], project.json()["knowledge_space_id"], company["id"]],
    )
    own_sid = await space_id_of(client, emp_h, "personal")
    own_rules = str((await rules_page(client, emp_h, own_sid))["id"])
    before = await version_count(client, emp_h, own_rules)
    note = await page(org, own_sid, "Заметка", h=emp_h)
    await store(client, note["id"], [paragraph("Личная заметка.", id="n1")], checkpoint=True)
    note_versions = await version_count(client, emp_h, note["id"])

    conversation = await start_conversation(client, emp_h, permission_mode="auto")
    for text in ("Мой секрет ПЕРСОНАЛЬНЫЙ-МАРКЕР: отвечай коротко", "И всегда пиши сроки задач"):
        posted = await send(client, emp_h, conversation["id"], text)
        assert posted.status_code == 202, posted.text
        await run_agent(app, ScriptedLLM(say("Хорошо, учту.")))

    worker = await workers.start(
        WORKER_LOOPS="agent_memory", AI_MEMORY_IDLE_SECONDS="0", AI_MEMORY_POLL_SECONDS="1"
    )
    assert await wait_updated_by_ai(client, emp_h, own_sid, ANALYSIS), worker.output()
    assert worker.alive, worker.output()
    assert any(
        "ПЕРСОНАЛЬНЫЙ-МАРКЕР" in json.dumps(r.body, ensure_ascii=False) for r in learning_provider.requests
    )
    assert await version_count(client, emp_h, own_rules) > before
    assert await version_count(client, emp_h, note["id"]) == note_versions

    for sid, (rules_id, versions) in shared.items():
        assert await version_count(client, org.h, rules_id) == versions, sid
        view = await agent_view(client, org.h, sid)
        assert isinstance(view["rules"], dict) and view["rules"]["updated_by_ai"] is False, sid
        assert "ПЕРСОНАЛЬНЫЙ-МАРКЕР" not in await markdown(client, org.h, rules_id)


SHARED_REPLY = (
    "<rules>- Задачи не длиннее недели.\n- У каждой задачи есть срок.</rules>\n"
    '<evidence sources="1,2">У каждой задачи есть срок.</evidence>'
)


async def test_background_analysis_changes_shared_rules_only_for_a_majority_of_people(
    client: Client, app: Litestar, provider: FakeProvider, workers: Workers
) -> None:
    provider.warmup_reply = Reply(text=SHARED_REPLY)
    provider.agent_replies = [Reply(text=SHARED_REPLY) for _ in range(20)]
    org = await register(client)
    manager, manager_h = await org.employee("pm@example.com")
    member, member_h = await org.employee("member@example.com")
    _, third_h = await org.employee("third@example.com")
    _, fourth_h = await org.employee("fourth@example.com")
    project = await client.post(
        f"{API}/projects", headers=org.h, json={"name": "Онбординг", "manager_id": manager["id"]}
    )
    assert project.status_code == 201, project.text
    joined = await client.put(
        f"{API}/projects/{project.json()['id']}/members/{member['id']}", headers=org.h, json={}
    )
    assert joined.status_code == 200, joined.text
    project_sid = project.json()["knowledge_space_id"]
    project_doc = await page(org, project_sid, "План онбординга")
    project_rules = await rules_with_text(client, org.h, project_sid, "Исходное правило проекта.")
    project_versions = await version_count(client, org.h, project_rules)

    crowded = await space(org, "Компания")
    crowded_doc = await page(org, crowded["id"], "Регламент")
    lonely = await space(org, "Склад")
    lonely_doc = await page(org, lonely["id"], "Инструкция")
    other = await client.post(f"{API}/projects", headers=org.h, json={"name": "Другой"})
    org_sid = await space_id_of(client, org.h, "organization")
    untouched = await shared_rules(
        client, org, [crowded["id"], lonely["id"], org_sid, other.json()["knowledge_space_id"]]
    )
    own_sid = await space_id_of(client, manager_h, "personal")
    own_rules = str((await rules_page(client, manager_h, own_sid))["id"])
    own_versions = await version_count(client, manager_h, own_rules)

    practice = "У каждой задачи должен быть срок, и задачи не длиннее недели"
    project_context = {"kind": "kb_document", "kb_document_id": project_doc["id"]}
    crowded_context = {"kind": "kb_document", "kb_document_id": crowded_doc["id"]}
    lonely_context = {"kind": "kb_document", "kb_document_id": lonely_doc["id"]}
    conversations = [
        (manager_h, project_context),
        (member_h, project_context),
        (manager_h, crowded_context),
        (member_h, crowded_context),
        (third_h, crowded_context),
        (fourth_h, crowded_context),
        (third_h, lonely_context),
    ]
    for h, context in conversations:
        conversation = await start_conversation(client, h, permission_mode="auto")
        posted = await send(client, h, conversation["id"], practice, page_context=context)
        assert posted.status_code == 202, posted.text
        await run_agent(app, ScriptedLLM(say("Понял.")))

    worker = await workers.start(
        WORKER_LOOPS="agent_memory", AI_MEMORY_IDLE_SECONDS="0", AI_MEMORY_POLL_SECONDS="1"
    )
    assert await wait_updated_by_ai(client, org.h, project_sid, ANALYSIS), worker.output()
    assert await version_count(client, org.h, project_rules) > project_versions
    assert "У каждой задачи есть срок." in await markdown(client, org.h, project_rules)
    await asyncio.sleep(15)
    assert worker.alive, worker.output()

    for sid, (rules_id, versions) in untouched.items():
        assert await version_count(client, org.h, rules_id) == versions, sid
        view = await agent_view(client, org.h, sid)
        assert isinstance(view["rules"], dict) and view["rules"]["updated_by_ai"] is False, sid
    assert await version_count(client, manager_h, own_rules) == own_versions
    personal_view = await agent_view(client, manager_h, own_sid)
    assert isinstance(personal_view["rules"], dict) and personal_view["rules"]["updated_by_ai"] is False
