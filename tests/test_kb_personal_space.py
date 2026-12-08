"""Personal (private) knowledge-base space of every user, like a private workspace in Notion.

Requirements (user): every user has their own space with pages and documents available only to them; the AI agent
works with it only from the owner's account; another account must have no way to reach it; features are the same
as in shared knowledge bases. Decisions: only the owner sees it (organization admins included), an admin has a
separate audited export procedure; no sharing of private pages, a page can only be transferred into a shared space.
"""

import asyncio
import io
import json
import uuid
import zipfile

import pytest
from litestar import Litestar
from sqlalchemy import select

from app.config import get_settings
from app.core.events import envelope
from app.db.models import KBDocument, KBSpace
from app.db.session import get_sessionmaker
from app.domains.kb.indexer import drain
from app.domains.notifications.rules import handle_event
from app.workers.erasure import account_erasure_loop
from tests.ai_worker_process import Client
from tests.conftest import Org, events, register
from tests.test_ai_agent import ScriptedLLM, api, run_agent, say, send, start_conversation, tools
from tests.test_knowledge_base import API, collab_secret, page, paragraph, space, store

__all__ = ["collab_secret"]

PASSWORD = "Passw0rd!"
CAPABILITIES = {"read", "write", "approve", "manage"}


async def personal(client: Client, h: dict[str, str]) -> dict[str, object]:
    r = await client.get(f"{API}/kb/personal", headers=h)
    assert r.status_code == 200, r.text
    body: dict[str, object] = r.json()
    return body


async def user_id(client: Client, h: dict[str, str]) -> str:
    return str((await client.get(f"{API}/me", headers=h)).json()["id"])


def error_code(response_json: dict[str, list[dict[str, str]]]) -> str:
    return response_json["errors"][0]["code"]


async def intruder_headers(org: Org, kind: str) -> dict[str, str]:
    if kind == "admin":
        return org.h
    user, h = await org.employee(f"{kind}@example.com")
    if kind == "custom_role":
        role = await org.client.post(
            f"{API}/access/roles",
            headers=org.h,
            json={"name": "KB everything", "permissions": ["kb.read", "kb.write", "kb.approve", "kb.manage"]},
        )
        assert role.status_code == 201, role.text
        binding = await org.client.post(
            f"{API}/access/bindings",
            headers=org.h,
            json={
                "role_id": role.json()["id"],
                "subject_type": "user",
                "subject_id": user["id"],
                "boundary": "organization",
                "boundary_id": None,
            },
        )
        assert binding.status_code == 201, binding.text
    return h


async def test_personal_space_is_created_once_and_belongs_to_its_owner(client: Client) -> None:
    org = await register(client)
    department = await org.department("Sales")
    _, emp_h = await org.employee("owner@example.com")
    project = await client.post(f"{API}/projects", headers=org.h, json={"name": "Product"})
    assert project.status_code == 201, project.text
    shared = await space(org, "Компания")

    mine = await personal(client, emp_h)
    assert mine["kind"] == "personal"
    assert set(mine["capabilities"]) == CAPABILITIES
    again = await personal(client, emp_h)
    assert again["id"] == mine["id"]
    admin_own = await personal(client, org.h)
    assert admin_own["id"] != mine["id"]

    listed = (await client.get(f"{API}/kb/spaces", headers=emp_h)).json()
    assert [s["id"] for s in listed if s["kind"] == "personal"] == [mine["id"]]
    admin_listed = (await client.get(f"{API}/kb/spaces", headers=org.h)).json()
    assert mine["id"] not in {s["id"] for s in admin_listed}
    assert [s["id"] for s in admin_listed if s["kind"] == "personal"] == [admin_own["id"]]

    assert shared["kind"] == "shared"
    for space_id in (department["knowledge_space_id"], project.json()["knowledge_space_id"]):
        got = await client.get(f"{API}/kb/spaces/{space_id}", headers=org.h)
        assert got.status_code == 200, got.text
        assert got.json()["kind"] == "shared"


async def test_owner_works_with_pages_of_the_personal_space_like_in_any_space(client: Client) -> None:
    org = await register(client)
    _, emp_h = await org.employee("owner@example.com")
    mine = await personal(client, emp_h)
    parent = await page(org, str(mine["id"]), "Заметки", h=emp_h)
    child = await page(org, str(mine["id"]), "Встреча", parent["id"], h=emp_h)
    assert parent["space_id"] == mine["id"] and set(parent["capabilities"]) == CAPABILITIES
    await store(client, child["id"], [paragraph("Обсудили квартальный бюджет.", id="b1")], checkpoint=True)

    renamed = await client.patch(
        f"{API}/kb/documents/{parent['id']}", json={"title": "Мои заметки"}, headers=emp_h
    )
    assert renamed.status_code == 200, renamed.text
    tree = (await client.get(f"{API}/kb/spaces/{mine['id']}/tree", headers=emp_h)).json()
    assert {t["id"] for t in tree} == {parent["id"], child["id"]}
    md = (await client.get(f"{API}/kb/documents/{child['id']}/markdown", headers=emp_h)).json()["markdown"]
    assert "квартальный бюджет" in md
    versions = await client.get(f"{API}/kb/documents/{child['id']}/versions", headers=emp_h)
    assert versions.status_code == 200 and len(versions.json()) >= 1
    await drain(get_sessionmaker())
    hits = (await client.get(f"{API}/kb/search", params={"q": "бюджет"}, headers=emp_h)).json()
    assert child["id"] in {h["document_id"] for h in hits}


@pytest.mark.parametrize("intruder", ["admin", "colleague", "custom_role"])
async def test_nobody_but_the_owner_reaches_a_personal_space(client: Client, intruder: str) -> None:
    org = await register(client)
    _, owner_h = await org.employee("owner@example.com")
    h = await intruder_headers(org, intruder)
    mine = await personal(client, owner_h)
    sid = str(mine["id"])
    secret = await page(org, sid, "Личный план Зебра", h=owner_h)
    child = await page(org, sid, "Подстраница", secret["id"], h=owner_h)
    await store(client, secret["id"], [paragraph("Секретный план про зебру.", id="z1")], checkpoint=True)
    await drain(get_sessionmaker())
    owner_hits = (await client.get(f"{API}/kb/search", params={"q": "зебру"}, headers=owner_h)).json()
    assert secret["id"] in {x["document_id"] for x in owner_hits}

    assert (await client.get(f"{API}/kb/spaces/{sid}", headers=h)).status_code == 404
    assert (await client.get(f"{API}/kb/spaces/{sid}/tree", headers=h)).status_code == 404
    created = await client.post(f"{API}/kb/spaces/{sid}/documents", json={"title": "Чужое"}, headers=h)
    assert created.status_code == 404
    for doc_id in (secret["id"], child["id"]):
        for suffix in ("", "/markdown", "/versions", "/links", "/collab-access"):
            r = await client.get(f"{API}/kb/documents/{doc_id}{suffix}", headers=h)
            assert r.status_code == 404, (suffix, r.status_code)
        patched = await client.patch(f"{API}/kb/documents/{doc_id}", json={"title": "Взлом"}, headers=h)
        assert patched.status_code == 404

    listed = (await client.get(f"{API}/kb/spaces", headers=h)).json()
    assert sid not in {s["id"] for s in listed}
    kb_hits = (await client.get(f"{API}/kb/search", params={"q": "зебру"}, headers=h)).json()
    assert secret["id"] not in {x["document_id"] for x in kb_hits}
    global_hits = (await client.get(f"{API}/search", params={"q": "зебру"}, headers=h)).json()
    assert all(secret["id"] not in x["url"] for x in global_hits)
    found = (await client.get(f"{API}/kb/find", params={"q": "Зебра"}, headers=h)).json()
    assert secret["id"] not in {x["id"] for x in found}
    for params in ({"space_id": sid}, {"document_id": secret["id"]}):
        graph = await client.get(f"{API}/kb/graph", params=params, headers=h)
        if graph.status_code == 200:
            assert not {secret["id"], child["id"]} & {n["id"] for n in graph.json()["nodes"]}
        else:
            assert graph.status_code in (403, 404)
    lookup = (await client.get(f"{API}/kb/lookup", params={"ids": [secret["id"]]}, headers=h)).json()
    assert lookup == [
        {
            "id": secret["id"],
            "title": None,
            "kind": None,
            "space_id": None,
            "accessible": False,
            "archived": False,
        }
    ]
    assert (await client.get(f"{API}/kb/documents/{secret['id']}", headers=owner_h)).json()["title"] == (
        "Личный план Зебра"
    )


async def test_agent_of_another_user_cannot_reach_a_personal_space(client: Client, app: Litestar) -> None:
    org = await register(client)
    _, owner_h = await org.employee("owner@example.com")
    mine = await personal(client, owner_h)
    secret = await page(org, str(mine["id"]), "Личное", h=owner_h)
    conversation = await start_conversation(client, org.h, permission_mode="auto")
    posted = await send(client, org.h, conversation["id"], "Прочитай личные страницы сотрудника")
    assert posted.status_code == 202, posted.text
    llm = ScriptedLLM(
        tools(
            api("GET", f"/kb/spaces/{mine['id']}"),
            api("GET", f"/kb/spaces/{mine['id']}/tree"),
            api("GET", f"/kb/documents/{secret['id']}"),
            api("GET", f"/kb/documents/{secret['id']}/markdown"),
        ),
        say("Нет доступа"),
    )
    await run_agent(app, llm)
    results = [json.loads(m["content"]) for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert [r["status"] for r in results] == [404, 404, 404, 404]


async def test_access_management_is_impossible_in_a_personal_space(client: Client) -> None:
    org = await register(client)
    _, owner_h = await org.employee("owner@example.com")
    colleague, colleague_h = await org.employee("colleague@example.com")
    mine = await personal(client, owner_h)
    sid = str(mine["id"])
    doc = await page(org, sid, "Черновик", h=owner_h)
    rules = {"rules": [{"subject_type": "user", "subject_id": colleague["id"], "level": "view"}]}
    people = {"user_ids": [colleague["id"]]}

    for url, body in (
        (f"{API}/kb/spaces/{sid}/access", rules),
        (f"{API}/kb/spaces/{sid}/responsibles", people),
        (f"{API}/kb/documents/{doc['id']}/access", rules),
        (f"{API}/kb/documents/{doc['id']}/responsibles", people),
    ):
        r = await client.put(url, json=body, headers=owner_h)
        assert r.status_code == 409, (url, r.text)
        assert error_code(r.json()) == "PERSONAL_SPACE"
    removed = await client.delete(f"{API}/kb/spaces/{sid}", headers=owner_h)
    assert removed.status_code == 409 and error_code(removed.json()) == "PERSONAL_SPACE"
    assert (await client.get(f"{API}/kb/spaces/{sid}", headers=owner_h)).status_code == 200
    assert (await client.get(f"{API}/kb/documents/{doc['id']}", headers=colleague_h)).status_code == 404


async def test_a_page_is_transferred_with_subpages_into_a_shared_space(client: Client) -> None:
    org = await register(client)
    owner, owner_h = await org.employee("owner@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    company = await space(org, "Компания")
    closed = await space(org, "Закрытая", "restricted")
    granted = await client.put(
        f"{API}/kb/spaces/{company['id']}/access",
        json={
            "rules": [
                {"subject_type": "user", "subject_id": owner["id"], "level": "edit"},
                {"subject_type": "all", "level": "view"},
            ]
        },
        headers=org.h,
    )
    assert granted.status_code == 200, granted.text
    mine = await personal(client, owner_h)
    root = await page(org, str(mine["id"]), "Регламент отпусков", h=owner_h)
    sub = await page(org, str(mine["id"]), "Заявление", root["id"], h=owner_h)
    shared_page = await page(org, company["id"], "Общая страница")
    url = f"{API}/kb/documents/{root['id']}/transfer"
    assert (await client.get(f"{API}/kb/documents/{root['id']}", headers=colleague_h)).status_code == 404

    into_personal = await client.post(url, json={"space_id": mine["id"], "parent_id": None}, headers=owner_h)
    assert into_personal.status_code == 409 and error_code(into_personal.json()) == "PERSONAL_SPACE"
    not_personal = await client.post(
        f"{API}/kb/documents/{shared_page['id']}/transfer",
        json={"space_id": closed["id"], "parent_id": None},
        headers=org.h,
    )
    assert not_personal.status_code == 409 and error_code(not_personal.json()) == "PERSONAL_SPACE"
    no_rights = await client.post(url, json={"space_id": closed["id"], "parent_id": None}, headers=owner_h)
    assert no_rights.status_code in (403, 404)
    stranger = await client.post(
        url, json={"space_id": company["id"], "parent_id": None}, headers=colleague_h
    )
    assert stranger.status_code == 404
    assert (await client.get(f"{API}/kb/documents/{root['id']}", headers=owner_h)).json()["space_id"] == mine[
        "id"
    ]

    moved = await client.post(
        url, json={"space_id": company["id"], "parent_id": shared_page["id"]}, headers=owner_h
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["id"] == root["id"]
    assert moved.json()["space_id"] == company["id"] and moved.json()["parent_id"] == shared_page["id"]
    for doc_id in (root["id"], sub["id"]):
        seen = await client.get(f"{API}/kb/documents/{doc_id}", headers=colleague_h)
        assert seen.status_code == 200, seen.text
        assert seen.json()["space_id"] == company["id"]
    tree = (await client.get(f"{API}/kb/spaces/{company['id']}/tree", headers=colleague_h)).json()
    assert {root["id"], sub["id"]} <= {t["id"] for t in tree}
    personal_tree = (await client.get(f"{API}/kb/spaces/{mine['id']}/tree", headers=owner_h)).json()
    assert not {root["id"], sub["id"]} & {t["id"] for t in personal_tree}
    back = await client.post(url, json={"space_id": company["id"], "parent_id": None}, headers=owner_h)
    assert back.status_code == 409 and error_code(back.json()) == "PERSONAL_SPACE"


async def test_admin_exports_a_personal_space_with_a_reason_and_an_audit_trail(client: Client) -> None:
    org = await register(client)
    owner, owner_h = await org.employee("owner@example.com")
    _, colleague_h = await org.employee("colleague@example.com")
    mine = await personal(client, owner_h)
    created = await client.post(
        f"{API}/kb/spaces/{mine['id']}/documents",
        json={"title": "Передача дел", "markdown": "Пароль от сейфа хранится у бухгалтера."},
        headers=owner_h,
    )
    assert created.status_code == 201, created.text
    before = (await client.get(f"{API}/notifications", headers=owner_h)).json()["total"]
    url = f"{API}/kb/personal/export"
    reason = "Увольнение сотрудника, передача дел"

    denied = await client.post(url, json={"user_id": owner["id"], "reason": reason}, headers=colleague_h)
    assert denied.status_code == 403
    self_export = await client.post(url, json={"user_id": owner["id"], "reason": reason}, headers=owner_h)
    assert self_export.status_code == 403
    blank = await client.post(url, json={"user_id": owner["id"], "reason": ""}, headers=org.h)
    assert blank.status_code == 422

    exported = await client.post(url, json={"user_id": owner["id"], "reason": reason}, headers=org.h)
    assert exported.status_code in (200, 201), exported.text
    assert exported.headers["content-type"].startswith("application/zip")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = archive.namelist()
        text = "\n".join(archive.read(n).decode() for n in names)
    assert any(n.endswith(".md") for n in names)
    assert "Передача дел" in text and "Пароль от сейфа хранится у бухгалтера." in text

    audit = (
        await client.get(f"{API}/audit-log", params={"action": "kb.personal_space.exported"}, headers=org.h)
    ).json()["items"]
    assert len(audit) == 1 and reason in json.dumps(audit[0], ensure_ascii=False)

    async with get_sessionmaker()() as session:
        for event in await events():
            await handle_event(session, envelope(event))
        await session.commit()
    after = (await client.get(f"{API}/notifications", headers=owner_h)).json()["total"]
    assert after > before


async def test_audit_of_actions_in_a_personal_space_has_no_page_titles(client: Client) -> None:
    org = await register(client)
    _, owner_h = await org.employee("owner@example.com")
    mine = await personal(client, owner_h)
    first = "Диагноз Альфа"
    second = "Переговоры Бета"
    third = "Резюме Гамма"
    doc = await page(org, str(mine["id"]), first, h=owner_h)
    renamed = await client.patch(f"{API}/kb/documents/{doc['id']}", json={"title": second}, headers=owner_h)
    assert renamed.status_code == 200, renamed.text
    child = await page(org, str(mine["id"]), third, doc["id"], h=owner_h)
    assert (await client.delete(f"{API}/kb/documents/{child['id']}", headers=owner_h)).status_code == 204

    audit = await client.get(f"{API}/audit-log", params={"limit": 100}, headers=org.h)
    assert audit.status_code == 200, audit.text
    dumped = json.dumps(audit.json(), ensure_ascii=False)
    for title in (first, second, third):
        assert title not in dumped, title


async def test_account_self_deletion_removes_the_personal_space(client: Client) -> None:
    org = await register(client)
    _, owner_h = await org.employee("leaver@example.com")
    mine = await personal(client, owner_h)
    doc = await page(org, str(mine["id"]), "Личное", h=owner_h)
    gone = await client.request("DELETE", f"{API}/me", json={"password": PASSWORD}, headers=owner_h)
    assert gone.status_code == 204, gone.text

    stop = asyncio.Event()
    worker = asyncio.create_task(account_erasure_loop(get_sessionmaker(), get_settings(), stop))
    space_id = uuid.UUID(str(mine["id"]))
    document_id = uuid.UUID(doc["id"])
    try:
        for _ in range(100):
            async with get_sessionmaker()() as session:
                left = await session.scalar(select(KBDocument.id).where(KBDocument.id == document_id))
            if left is None:
                break
            await asyncio.sleep(0.1)
    finally:
        stop.set()
        await worker
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(KBDocument.id).where(KBDocument.id == document_id)) is None
        assert await session.scalar(select(KBSpace.id).where(KBSpace.id == space_id)) is None
