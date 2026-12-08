"""Knowledge base API: spaces and rights, page tree, collab stores, links, imports, versions, proposals."""

import base64
import io
import uuid
import zipfile
from collections.abc import Iterator
from typing import Any

import pytest
from litestar.testing import AsyncTestClient

from app.config import get_settings
from app.core.auth import load_current_user
from app.db.session import get_sessionmaker
from app.domains.knowledge_base import access, collab, contents, proposals
from app.domains.knowledge_base.collab import Applied
from app.domains.knowledge_base.content.schema import Node, block_id, normalize_doc, top_blocks
from app.domains.knowledge_base.proposals import Draft
from tests.conftest import Org, events, register
from tests.test_ai_agent import PNG, make_pdf

SECRET = "collab-test-secret"
API = "/api/v1"


@pytest.fixture(autouse=True)
def collab_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "collab_internal_secret", SECRET)


def paragraph(text: str, *, id: str | None = None, extra: list[Node] | None = None) -> Node:
    node: Node = {"type": "paragraph", "content": [{"type": "text", "text": text}, *(extra or [])]}
    if id:
        node["attrs"] = {"id": id}
    return node


def mention(document_id: str, label: str = "doc") -> Node:
    return {"type": "docMention", "attrs": {"documentId": document_id, "label": label}}


async def store(
    client: AsyncTestClient[Any],
    document_id: str,
    blocks: list[Node],
    *,
    checkpoint: bool = False,
    editors: list[str] | None = None,
) -> Any:
    r = await client.put(
        f"{API}/internal/kb/documents/{document_id}/state",
        json={
            "ydoc_state": base64.b64encode(b"yjs-state").decode(),
            "content": {"type": "doc", "content": blocks},
            "editor_ids": editors or [],
            "checkpoint": checkpoint,
        },
        headers={"X-Collab-Secret": SECRET},
    )
    assert r.status_code == 200, r.text
    return r.json()


async def space(org: Org, name: str = "Продукт", visibility: str = "organization") -> dict[str, Any]:
    r = await org.client.post(
        f"{API}/kb/spaces", json={"name": name, "visibility": visibility}, headers=org.h
    )
    assert r.status_code == 201, r.text
    return r.json()


async def page(
    org: Org, space_id: str, title: str, parent_id: str | None = None, h: dict[str, str] | None = None
) -> dict[str, Any]:
    r = await org.client.post(
        f"{API}/kb/spaces/{space_id}/documents",
        json={"title": title, "parent_id": parent_id},
        headers=h or org.h,
    )
    assert r.status_code == 201, r.text
    return r.json()


class FakeCollab:
    """Applies operations like the collab service does and stores the result through the internal API."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.edit_before_apply: Node | None = None

    async def _store(self, document_id: uuid.UUID, doc: Node) -> None:
        async with get_sessionmaker()() as session, session.begin():
            await contents.store_state(
                session, document_id, ydoc_state=b"y", content_json=doc, editor_ids=[], checkpoint_now=False
            )

    async def _current(self, document_id: uuid.UUID) -> Node:
        async with get_sessionmaker()() as session:
            stored = await contents.get_content(session, document_id)
            return normalize_doc(stored.content_json)

    async def apply(self, document_id: uuid.UUID, operations: list[dict[str, object]]) -> Applied:
        self.calls.append("apply")
        if self.edit_before_apply is not None:
            await self._store(document_id, self.edit_before_apply)
        doc = await self._current(document_id)
        blocks = top_blocks(doc)
        statuses: dict[str, str] = {}
        for op in operations:
            index = next((i for i, b in enumerate(blocks) if block_id(b) == op["block_id"]), None)
            after = op["after"] if isinstance(op["after"], list) else []
            if index is None or (op["op"] in ("replace", "delete") and blocks[index] != op["before"]):
                statuses[str(op["id"])] = "conflict"
                continue
            match op["op"]:
                case "replace":
                    blocks[index : index + 1] = after
                case "delete":
                    del blocks[index]
                case "insert_after":
                    blocks[index + 1 : index + 1] = after
                case "insert_before":
                    blocks[index:index] = after
            statuses[str(op["id"])] = "applied"
        result = normalize_doc({"type": "doc", "content": blocks})
        await self._store(document_id, result)
        return Applied(statuses=statuses, content=result)

    async def replace(self, document_id: uuid.UUID, doc: Node) -> Node:
        self.calls.append("replace")
        await self._store(document_id, doc)
        return doc


@pytest.fixture
def fake_collab() -> Iterator[FakeCollab]:
    fake = FakeCollab()
    previous = collab.get_client()
    collab.set_client(fake)
    yield fake
    collab.set_client(previous)


# ------------------------------------------------------------------ spaces and rights


async def test_space_rights_and_visibility(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    emea = await org.department("EMEA", sales["id"])
    _, emp_h = await org.employee("emp@example.com", department_id=emea["id"])
    _, other_h = await org.employee("other@example.com")

    r = await client.post(f"{API}/kb/spaces", json={"name": "Мой"}, headers=emp_h)
    assert r.status_code == 403

    company = await space(org, "Компания")
    secret = await space(org, "Секретно", "restricted")
    assert company["level"] == "manage"

    listed = (await client.get(f"{API}/kb/spaces", headers=emp_h)).json()
    department_spaces = {sales["knowledge_space_id"], emea["knowledge_space_id"]}
    assert [s["name"] for s in listed if s["id"] not in department_spaces] == ["Компания"]
    assert department_spaces <= {s["id"] for s in listed}
    assert all(s["level"] == "view" for s in listed)
    other_listed = (await client.get(f"{API}/kb/spaces", headers=other_h)).json()
    assert not department_spaces & {s["id"] for s in other_listed}
    assert (await client.get(f"{API}/kb/spaces/{secret['id']}", headers=emp_h)).status_code == 404

    # viewers cannot create pages
    r = await client.post(f"{API}/kb/spaces/{company['id']}/documents", json={"title": "x"}, headers=emp_h)
    assert r.status_code == 403

    # a rule for the parent department covers sub-departments
    r = await client.put(
        f"{API}/kb/spaces/{secret['id']}/access",
        json={
            "rules": [
                {"subject_type": "department", "subject_id": sales["id"], "level": "edit"},
                {"subject_type": "role", "subject_role": "methodist", "level": "view"},
            ]
        },
        headers=org.h,
    )
    assert r.status_code == 200, r.text
    assert {x["subject_name"] for x in r.json()} == {"Sales", "Methodist"}
    assert (await client.get(f"{API}/kb/spaces/{secret['id']}", headers=emp_h)).json()["level"] == "edit"
    assert (await client.get(f"{API}/kb/spaces/{secret['id']}", headers=other_h)).status_code == 404
    created = await page(org, secret["id"], "От сотрудника", h=emp_h)
    assert created["level"] == "edit"
    assert await events("kb.space.access_changed")

    # a subtree granted alone: the user sees the space with just that branch
    root = await page(org, company["id"], "Корень")
    hidden = await page(org, secret["id"], "Скрытая ветка")
    child = await page(org, secret["id"], "Ветка", hidden["id"])
    r = await client.put(
        f"{API}/kb/documents/{hidden['id']}/access",
        json={
            "rules": [
                {"subject_type": "user", "subject_id": (await me(client, other_h))["id"], "level": "view"}
            ]
        },
        headers=org.h,
    )
    assert r.status_code == 200, r.text
    tree = (await client.get(f"{API}/kb/spaces/{secret['id']}/tree", headers=other_h)).json()
    assert {t["id"] for t in tree} == {hidden["id"], child["id"]}
    assert next(t for t in tree if t["id"] == hidden["id"])["parent_id"] is None
    assert (await client.get(f"{API}/kb/documents/{created['id']}", headers=other_h)).status_code == 404
    assert (await client.get(f"{API}/kb/documents/{root['id']}", headers=other_h)).status_code == 200


async def me(client: AsyncTestClient[Any], h: dict[str, str]) -> dict[str, Any]:
    return (await client.get(f"{API}/me", headers=h)).json()


async def test_responsible_person_can_approve(client: AsyncTestClient[Any], fake_collab: FakeCollab) -> None:
    org = await register(client)
    owner, owner_h = await org.employee("owner@example.com")
    s = await space(org)
    doc = await page(org, s["id"], "Регламент")
    await store(client, doc["id"], [paragraph("Старый текст", id="b1")])
    r = await client.put(
        f"{API}/kb/documents/{doc['id']}/responsibles", json={"user_ids": [owner["id"]]}, headers=org.h
    )
    assert r.status_code == 200, r.text
    detail = (await client.get(f"{API}/kb/documents/{doc['id']}", headers=owner_h)).json()
    assert detail["level"] == "approve"
    assert [u["id"] for u in detail["responsibles"]] == [owner["id"]]


# ------------------------------------------------------------------ tree


async def test_page_tree_move_and_archive(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    s = await space(org)
    a = await page(org, s["id"], "A")
    b = await page(org, s["id"], "B")
    a1 = await page(org, s["id"], "A1", a["id"])
    a11 = await page(org, s["id"], "A11", a1["id"])
    assert a11["breadcrumbs"] == [{"id": a["id"], "title": "A"}, {"id": a1["id"], "title": "A1"}]

    r = await client.post(f"{API}/kb/documents/{a1['id']}/move", json={"parent_id": b["id"]}, headers=org.h)
    assert r.status_code == 200, r.text
    moved = (await client.get(f"{API}/kb/documents/{a11['id']}", headers=org.h)).json()
    assert [c["title"] for c in moved["breadcrumbs"]] == ["B", "A1"]
    r = await client.post(f"{API}/kb/documents/{b['id']}/move", json={"parent_id": a11["id"]}, headers=org.h)
    assert r.status_code == 409

    r = await client.post(
        f"{API}/kb/documents/{b['id']}/move", json={"parent_id": None, "position": 0}, headers=org.h
    )
    tree = (await client.get(f"{API}/kb/spaces/{s['id']}/tree", headers=org.h)).json()
    roots = sorted((t for t in tree if t["parent_id"] is None), key=lambda t: t["position"])
    assert [t["title"] for t in roots] == ["B", "A"]

    r = await client.delete(f"{API}/kb/documents/{b['id']}", headers=org.h)
    assert r.status_code == 204
    tree = (await client.get(f"{API}/kb/spaces/{s['id']}/tree", headers=org.h)).json()
    assert [t["title"] for t in tree] == ["A"]
    assert (await client.get(f"{API}/kb/documents/{a11['id']}", headers=org.h)).status_code == 404


# ------------------------------------------------------------------ collab stores, versions, links


async def test_collab_store_versions_and_content_links(
    client: AsyncTestClient[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org)
    secret = await space(org, "Закрытая", "restricted")
    doc = await page(org, s["id"], "Документ")
    target = await page(org, s["id"], "Цель")
    hidden = await page(org, secret["id"], "Тайна")

    url = f"{API}/internal/kb/documents/{doc['id']}/state"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers={"X-Collab-Secret": "wrong"})).status_code == 401
    state = (await client.get(url, headers={"X-Collab-Secret": SECRET})).json()
    assert state["ydoc_state"] is None and state["content"]["type"] == "doc"

    admin_id = (await me(client, org.h))["id"]
    unsafe: Node = {
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "x", "marks": [{"type": "link", "attrs": {"href": "javascript:1"}}]}
        ],
    }
    first = await store(
        client,
        doc["id"],
        [paragraph("См. ", id="p1", extra=[mention(target["id"]), mention(hidden["id"])]), unsafe],
        editors=[admin_id, str(uuid.uuid4())],
    )
    assert first == {"revision": 2, "version_number": 1}
    state = (await client.get(url, headers={"X-Collab-Secret": SECRET})).json()
    assert base64.b64decode(state["ydoc_state"]) == b"yjs-state"
    assert "marks" not in state["content"]["content"][1]["content"][0]

    # within the interval no new version; a checkpoint cuts one; unchanged content cuts none
    second = await store(client, doc["id"], [paragraph("Новый текст", id="p1")])
    assert second == {"revision": 3, "version_number": None}
    third = await store(client, doc["id"], [paragraph("Новый текст", id="p1")], checkpoint=True)
    assert third == {"revision": 3, "version_number": 2}
    assert (await store(client, doc["id"], [paragraph("Новый текст", id="p1")], checkpoint=True))[
        "version_number"
    ] is None
    monkeypatch.setattr(get_settings(), "kb_version_interval_minutes", 0)
    assert (await store(client, doc["id"], [paragraph("Ещё", id="p1", extra=[mention(target["id"])])]))[
        "version_number"
    ] == 3

    versions = (await client.get(f"{API}/kb/documents/{doc['id']}/versions", headers=org.h)).json()
    assert [v["number"] for v in versions] == [3, 2, 1]
    assert versions[0]["reason"] == "autosave" and versions[1]["reason"] == "checkpoint"
    v1 = (await client.get(f"{API}/kb/documents/{doc['id']}/versions/1", headers=org.h)).json()
    assert v1["content"]["content"][0]["content"][0]["text"] == "См. "

    out = (await client.get(f"{API}/kb/documents/{doc['id']}/links", headers=emp_h)).json()
    assert [(link["document_id"], link["direction"]) for link in out] == [(target["id"], "outgoing")]
    back = (await client.get(f"{API}/kb/documents/{target['id']}/links", headers=emp_h)).json()
    assert [(link["document_id"], link["direction"], link["source_block_id"]) for link in back] == [
        (doc["id"], "incoming", "p1")
    ]

    lookup = (
        await client.get(f"{API}/kb/lookup", params={"ids": [target["id"], hidden["id"]]}, headers=emp_h)
    ).json()
    assert lookup[0]["title"] == "Цель" and lookup[1] == {
        "id": hidden["id"],
        "title": None,
        "kind": None,
        "space_id": None,
        "accessible": False,
        "archived": False,
    }
    await client.patch(f"{API}/kb/documents/{target['id']}", json={"title": "Цель 2"}, headers=org.h)
    assert (await client.get(f"{API}/kb/lookup", params={"ids": [target["id"]]}, headers=emp_h)).json()[0][
        "title"
    ] == "Цель 2"


async def test_manual_relations_are_symmetric(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    s = await space(org)
    a = await page(org, s["id"], "A")
    b = await page(org, s["id"], "B")
    r = await client.post(
        f"{API}/kb/documents/{a['id']}/relations", json={"document_id": b["id"]}, headers=org.h
    )
    assert r.status_code == 201, r.text
    again = await client.post(
        f"{API}/kb/documents/{b['id']}/relations", json={"document_id": a["id"]}, headers=org.h
    )
    assert again.status_code == 409
    from_b = (await client.get(f"{API}/kb/documents/{b['id']}/links", headers=org.h)).json()
    assert [(x["document_id"], x["direction"]) for x in from_b] == [(a["id"], "related")]
    assert (
        await client.delete(f"{API}/kb/documents/{b['id']}/relations/{a['id']}", headers=org.h)
    ).status_code == 204
    assert (await client.get(f"{API}/kb/documents/{a['id']}/links", headers=org.h)).json() == []


# ------------------------------------------------------------------ imports and files


def make_docx() -> bytes:
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    r = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    body = (
        f"<w:document {w} {r}><w:body>"
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Регламент продаж</w:t></w:r></w:p>'
        '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Важно:</w:t></w:r><w:r><w:t xml:space="preserve"> звонить клиенту</w:t></w:r></w:p>'
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Шаг</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Звонок</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    styles = f'<w:styles {w}><w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style></w:styles>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        )
        zf.writestr("word/styles.xml", styles)
        zf.writestr("word/document.xml", body)
    return buf.getvalue()


async def upload(
    client: AsyncTestClient[Any], h: dict[str, str], space_id: str, filename: str, content: bytes, **data: str
) -> Any:
    return await client.post(
        f"{API}/kb/spaces/{space_id}/import", files={"file": (filename, content)}, data=data, headers=h
    )


async def test_imports_keep_the_original(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    s = await space(org)
    existing = await page(org, s["id"], "Политика")

    r = await upload(client, org.h, s["id"], "regl.docx", make_docx(), related_ids=existing["id"])
    assert r.status_code == 201, r.text
    docx = r.json()["document"]
    assert docx["kind"] == "page" and docx["title"] == "regl"
    types = [b["type"] for b in docx["content"]["content"]]
    assert types == ["heading", "paragraph", "table"]
    assert docx["content"]["content"][1]["content"][0]["marks"] == [{"type": "bold"}]
    assert docx["source_file"]["file_format"] == "docx"
    links = (await client.get(f"{API}/kb/documents/{docx['id']}/links", headers=org.h)).json()
    assert [(x["document_id"], x["direction"]) for x in links] == [(existing["id"], "related")]
    original = await client.get(docx["source_file"]["url"], headers=org.h)
    assert original.status_code == 200
    with (
        zipfile.ZipFile(io.BytesIO(original.content)) as actual_zip,
        zipfile.ZipFile(io.BytesIO(make_docx())) as expected_zip,
    ):
        assert actual_zip.namelist() == expected_zip.namelist()
        assert all(actual_zip.read(name) == expected_zip.read(name) for name in expected_zip.namelist())

    md = "# Заметки\n\nСм. [[Политика]] и [[Нет такого]].\n\n- [ ] сделать\n"
    r = await upload(client, org.h, s["id"], "notes.md", md.encode(), title="Мои заметки")
    assert r.status_code == 201, r.text
    notes = r.json()["document"]
    assert notes["title"] == "Мои заметки"
    mentions = [n for n in notes["content"]["content"][1]["content"] if n["type"] == "docMention"]
    assert [m["attrs"]["documentId"] for m in mentions] == [existing["id"]]
    assert [b["type"] for b in notes["content"]["content"]] == ["heading", "paragraph", "taskList"]

    r = await upload(client, org.h, s["id"], "plain.txt", "Первый\nабзац\n\nВторой".encode())
    assert [b["type"] for b in r.json()["document"]["content"]["content"]] == ["paragraph", "paragraph"]

    r = await upload(client, org.h, s["id"], "scan.pdf", make_pdf("Safety rules for the warehouse"))
    assert r.status_code == 201, r.text
    pdf = r.json()["document"]
    assert (
        pdf["kind"] == "file"
        and pdf["content"] is None
        and pdf["source_file"]["mime_type"] == "application/pdf"
    )
    r = await client.post(f"{API}/kb/documents/{pdf['id']}/convert", headers=org.h)
    assert r.status_code == 200, r.text
    converted = r.json()
    assert converted["document"]["id"] == pdf["id"] and converted["document"]["kind"] == "page"
    assert "Safety rules" in converted["document"]["content"]["content"][0]["content"][0]["text"]
    assert converted["note"]
    assert (await client.post(f"{API}/kb/documents/{pdf['id']}/convert", headers=org.h)).status_code == 409

    r = await upload(client, org.h, s["id"], "pic.png", PNG)
    assert r.status_code == 422


async def test_page_files_follow_document_access(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org, "Закрытая", "restricted")
    doc = await page(org, s["id"], "Doc")
    r = await client.post(
        f"{API}/kb/documents/{doc['id']}/files", files={"file": ("pic.png", PNG)}, headers=org.h
    )
    assert r.status_code == 201, r.text
    url = r.json()["url"]
    got = await client.get(url, headers=org.h)
    assert (
        got.status_code == 200
        and got.content == PNG
        and got.headers["content-disposition"].startswith("inline")
    )
    assert (await client.get(url, headers=emp_h)).status_code == 404


# ------------------------------------------------------------------ proposals and restore


async def _proposal(org: Org, document_id: str, drafts: list[Draft]) -> str:
    async with get_sessionmaker()() as session, session.begin():
        user = await load_current_user(
            session, uuid.UUID(org.id), uuid.UUID((await me(org.client, org.h))["id"])
        )
        assert user is not None
        document, _ = await access.get_document(session, user, uuid.UUID(document_id))
        proposal = await proposals.create(
            session, user, document, summary="Обновить ЦА", drafts=drafts, author_type="ai", source="ai_chat"
        )
        return str(proposal.id)


async def test_proposals_apply_conflict_and_rights(
    client: AsyncTestClient[Any], fake_collab: FakeCollab
) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org)
    doc = await page(org, s["id"], "ЦА")
    await store(
        client,
        doc["id"],
        [paragraph("Категория A", id="b1"), paragraph("Ограничение", id="b2"), paragraph("Итог", id="b3")],
    )

    with pytest.raises(Exception, match="Unknown|not in the page"):
        await _proposal(org, doc["id"], [Draft("replace", "nope", "x")])

    proposal_id = await _proposal(
        org,
        doc["id"],
        [
            Draft("replace", "b1", "Категории **A**, B и C"),
            Draft("delete", "b2"),
            Draft("insert_after", "b3", "## Новый раздел\n\nТекст"),
        ],
    )
    created = (await client.get(f"{API}/kb/proposals/{proposal_id}", headers=emp_h)).json()
    assert created["status"] == "pending" and created["can_apply"] is False
    ops = created["operations"]
    assert [o["op"] for o in ops] == ["replace", "delete", "insert_after"]
    assert ops[0]["after"][0]["attrs"]["id"] == "b1"
    listed = (await client.get(f"{API}/kb/documents/{doc['id']}/proposals", headers=org.h)).json()
    assert [p["id"] for p in listed] == [proposal_id]

    assert (
        await client.post(f"{API}/kb/proposals/{proposal_id}/apply", json={}, headers=emp_h)
    ).status_code == 403

    # someone edited b2 in the meantime: that operation conflicts, the others are applied
    fake_collab.edit_before_apply = normalize_doc(
        {
            "type": "doc",
            "content": [
                paragraph("Категория A", id="b1"),
                paragraph("Ограничение!", id="b2"),
                paragraph("Итог", id="b3"),
            ],
        }
    )
    r = await client.post(f"{API}/kb/proposals/{proposal_id}/apply", json={}, headers=org.h)
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["status"] == "partially_applied"
    assert [o["status"] for o in applied["operations"]] == ["applied", "conflict", "applied"]
    content = (await client.get(f"{API}/kb/documents/{doc['id']}", headers=org.h)).json()["content"]
    texts = [b["content"][0]["text"] if b.get("content") else "" for b in content["content"]]
    assert texts == ["Категории ", "Ограничение!", "Итог", "Новый раздел", "Текст"]
    versions = (await client.get(f"{API}/kb/documents/{doc['id']}/versions", headers=org.h)).json()
    assert versions[0]["reason"] == "proposal" and versions[0]["proposal_id"] == proposal_id
    assert (
        await client.post(f"{API}/kb/proposals/{proposal_id}/apply", json={}, headers=org.h)
    ).status_code == 409
    assert await events("kb.proposal.applied")

    rejected_id = await _proposal(org, doc["id"], [Draft("delete", "b3")])
    r = await client.post(f"{API}/kb/proposals/{rejected_id}/reject", headers=org.h)
    assert r.json()["status"] == "rejected"


async def test_restore_version_goes_through_collab(
    client: AsyncTestClient[Any], fake_collab: FakeCollab
) -> None:
    org = await register(client)
    s = await space(org)
    doc = await page(org, s["id"], "История")
    await store(client, doc["id"], [paragraph("Первая версия", id="b1")], checkpoint=True)
    await store(client, doc["id"], [paragraph("Вторая версия", id="b1")], checkpoint=True)
    r = await client.post(f"{API}/kb/documents/{doc['id']}/versions/1/restore", headers=org.h)
    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "restore"
    assert fake_collab.calls == ["replace"]
    content = (await client.get(f"{API}/kb/documents/{doc['id']}", headers=org.h)).json()["content"]
    assert content["content"][0]["content"][0]["text"] == "Первая версия"
    numbers = [
        v["number"]
        for v in (await client.get(f"{API}/kb/documents/{doc['id']}/versions", headers=org.h)).json()
    ]
    assert numbers == [3, 2, 1]


async def test_collab_access_levels(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org)
    doc = await page(org, s["id"], "Doc")
    viewer = (await client.get(f"{API}/kb/documents/{doc['id']}/collab-access", headers=emp_h)).json()
    assert viewer["level"] == "view" and viewer["read_only"] is True
    editor = (await client.get(f"{API}/kb/documents/{doc['id']}/collab-access", headers=org.h)).json()
    assert editor["read_only"] is False and editor["user"]["name"] == "Ada Admin"


async def test_link_graph_of_space_and_document(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org)
    closed = await space(org, "Закрытая", "restricted")
    a = await page(org, s["id"], "A")
    b = await page(org, s["id"], "B")
    c = await page(org, s["id"], "C")
    d = await page(org, s["id"], "D")
    hidden = await page(org, closed["id"], "Тайна")
    await client.post(f"{API}/kb/documents/{a['id']}/relations", json={"document_id": b["id"]}, headers=org.h)
    await store(
        client,
        a["id"],
        [
            paragraph("x", id="p1", extra=[mention(c["id"]), mention(hidden["id"])]),
            paragraph("y", id="p2", extra=[mention(c["id"])]),
        ],
    )
    await store(client, c["id"], [paragraph("z", id="p1", extra=[mention(d["id"])])])

    whole = (await client.get(f"{API}/kb/graph", params={"space_id": s["id"]}, headers=emp_h)).json()
    assert {n["title"] for n in whole["nodes"]} == {"A", "B", "C", "D"}
    edges = {(e["source"], e["target"], e["origin"], e["count"]) for e in whole["edges"]}
    pair = tuple(sorted([a["id"], b["id"]]))
    assert edges == {
        (pair[0], pair[1], "manual", 1),
        (a["id"], c["id"], "content", 2),
        (c["id"], d["id"], "content", 1),
    }
    assert {n["title"]: n["degree"] for n in whole["nodes"]} == {"A": 2, "B": 1, "C": 2, "D": 1}

    near = (await client.get(f"{API}/kb/graph", params={"document_id": a["id"]}, headers=emp_h)).json()
    assert {n["title"] for n in near["nodes"]} == {"A", "B", "C"}
    far = (
        await client.get(f"{API}/kb/graph", params={"document_id": a["id"], "depth": 2}, headers=emp_h)
    ).json()
    assert {n["title"] for n in far["nodes"]} == {"A", "B", "C", "D"}
    admin = (await client.get(f"{API}/kb/graph", params={"document_id": a["id"]}, headers=org.h)).json()
    assert "Тайна" in {n["title"] for n in admin["nodes"]}
    bad = await client.get(f"{API}/kb/graph", headers=org.h)
    assert bad.status_code == 422


async def test_custom_cover_replaces_the_generated_one(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    _, emp_h = await org.employee("emp@example.com")
    s = await space(org)
    doc = await page(org, s["id"], "С обложкой")
    assert doc["cover_url"] is None

    url = f"{API}/kb/documents/{doc['id']}/cover"
    assert (await client.put(url, files={"file": ("c.png", PNG)}, headers=emp_h)).status_code == 403
    assert (await client.put(url, files={"file": ("c.txt", b"text")}, headers=org.h)).status_code == 422
    first = (await client.put(url, files={"file": ("c.png", PNG)}, headers=org.h)).json()
    assert first["cover_url"].startswith(f"{API}/kb/files/")
    image = await client.get(first["cover_url"], headers=emp_h)
    assert image.status_code == 200 and image.content == PNG

    second = (await client.put(url, files={"file": ("d.png", PNG)}, headers=org.h)).json()
    assert second["cover_url"] != first["cover_url"]
    assert (await client.get(first["cover_url"], headers=org.h)).status_code == 404

    removed = await client.delete(url, headers=org.h)
    assert removed.status_code == 200 and removed.json()["cover_url"] is None
    assert (await client.get(second["cover_url"], headers=org.h)).status_code == 404
