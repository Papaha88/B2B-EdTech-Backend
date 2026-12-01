"""What the AI agent uses in the knowledge base: page Markdown with block ids, proposals, pages from Markdown,
and one search over lessons and pages."""

from typing import Any

from litestar.testing import AsyncTestClient

from app.db.session import get_sessionmaker
from app.domains.ai.tools import AGENT_HEADER
from app.domains.kb.indexer import drain
from tests.conftest import register
from tests.test_ai_assistant import SAFETY_BLOCKS, SECRET_BLOCKS, assign
from tests.test_knowledge_base import API, collab_secret, page, paragraph, space, store

__all__ = ["collab_secret"]


async def test_agent_reads_page_and_proposes_changes(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    public = await space(org, "Компания")
    closed = await space(org, "Закрытая", "restricted")
    doc = await page(org, public["id"], "Отпуск")
    await store(
        client,
        doc["id"],
        [paragraph("Отпуск 28 дней.", id="b1"), paragraph("Заявление за 2 недели.", id="b2")],
    )
    hidden = await page(org, closed["id"], "Премии")

    md = await client.get(f"{API}/kb/documents/{doc['id']}/markdown", headers=emp_h)
    assert md.status_code == 200, md.text
    assert (
        md.json()["markdown"]
        == "<!-- block:b1 -->\nОтпуск 28 дней.\n\n<!-- block:b2 -->\nЗаявление за 2 недели."
    )
    assert (await client.get(f"{API}/kb/documents/{hidden['id']}/markdown", headers=emp_h)).status_code == 404

    body = {
        "summary": "Уточнить срок",
        "operations": [{"op": "replace", "block_id": "b2", "markdown": "Заявление за 3 недели."}],
    }
    r = await client.post(
        f"{API}/kb/documents/{doc['id']}/proposals", json=body, headers={**emp_h, AGENT_HEADER: "1"}
    )
    assert r.status_code == 201, r.text
    proposal = r.json()
    assert (proposal["author_type"], proposal["source"], proposal["can_apply"]) == ("ai", "ai_agent", False)
    assert proposal["operations"][0]["after"][0]["attrs"]["id"] == "b2"
    pending = (await client.get(f"{API}/kb/documents/{doc['id']}/proposals", headers=org.h)).json()
    assert [p["id"] for p in pending] == [proposal["id"]] and pending[0]["can_apply"] is True

    own = await client.post(f"{API}/kb/documents/{doc['id']}/proposals", json=body, headers=org.h)
    assert (own.json()["author_type"], own.json()["source"]) == ("user", "user")
    bad = {"operations": [{"op": "delete", "block_id": "nope"}]}
    r = await client.post(f"{API}/kb/documents/{doc['id']}/proposals", json=bad, headers=emp_h)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "UNKNOWN_BLOCK"


async def test_page_created_from_markdown(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    public = await space(org, "Компания")
    target = await page(org, public["id"], "Отпуск")
    r = await client.post(
        f"{API}/kb/spaces/{public['id']}/documents",
        json={"title": "FAQ", "markdown": "## Вопросы\n\n- Сколько дней? См. [[Отпуск]]"},
        headers=org.h,
    )
    assert r.status_code == 201, r.text
    md = (await client.get(f"{API}/kb/documents/{r.json()['id']}/markdown", headers=org.h)).json()["markdown"]
    assert "## Вопросы" in md and f"doc:{target['id']}" in md


async def test_knowledge_search_covers_lessons_and_pages(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, emp_h = await org.employee("worker@example.com")
    safety = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    await org.published_lesson(SECRET_BLOCKS, title="Премии")
    await assign(client, org, safety["id"], emp["id"])
    public = await space(org, "Компания")
    closed = await space(org, "Закрытая", "restricted")
    rules = await page(org, public["id"], "Регламент склада")
    await store(
        client, rules["id"], [paragraph("Каска на складе выдаётся на входе.", id="k1")], checkpoint=True
    )
    secret = await page(org, closed["id"], "Склад директора")
    await store(client, secret["id"], [paragraph("Каска директора золотая.", id="s1")], checkpoint=True)
    await drain(get_sessionmaker())

    hits = (await client.get(f"{API}/search", params={"q": "каска склад"}, headers=emp_h)).json()
    assert {(h["kind"], h["url"]) for h in hits} == {
        ("lesson", f"/lessons/{safety['id']}"),
        ("kb_page", f"/kb/d/{rules['id']}#b-k1"),
    }
    assert all("золотая" not in h["content"] for h in hits)
    assert (await client.get(f"{API}/search", params={"q": ""}, headers=emp_h)).status_code == 422
