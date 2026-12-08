import json
import uuid
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from litestar.testing import AsyncTestClient
from sqlalchemy import select, update

from app.config import get_settings
from app.core.events import envelope
from app.core.security import hash_token
from app.db.base import EmailStatus, OutboxStatus
from app.db.models import Assignment, EmailTask, WorkspaceInvitation
from app.db.session import get_sessionmaker
from app.domains.assignments.service import expire_overdue
from app.main import create_app
from app.workers.loops import clickhouse_row, deliver_pending_emails, publish_outbox_batch
from tests.conftest import events, register


async def test_workspaces_catalog_and_invitations(client: AsyncTestClient[Any]) -> None:
    a = await register(client, "Alpha")
    b = await register(client, "Beta")
    c = await register(client, "Gamma")
    ws = (await client.post("/api/v1/workspaces", json={"name": "Shared"}, headers=a.h)).json()
    assert ws["kind"] == "cross_organization" and ws["owner_organization_id"] == a.id
    course = (
        await client.post(
            "/api/v1/courses", json={"title": "Shared course", "workspace_id": ws["id"]}, headers=a.h
        )
    ).json()
    lesson = await a.published_lesson(course_id=course["id"])
    assert lesson["workspace_id"] == ws["id"]

    # nothing visible to Beta yet: uniform 404 / empty catalog (tenant-filtered catalog, §12.5)
    assert (await client.get("/api/v1/catalog", headers=b.h)).json()["total"] == 0
    assert (await client.get(f"/api/v1/workspaces/{ws['id']}/members", headers=b.h)).status_code == 404
    assert (
        await client.post(
            f"/api/v1/workspaces/{ws['id']}/members", json={"organization_id": c.id}, headers=b.h
        )
    ).status_code == 404

    added = await client.post(
        f"/api/v1/workspaces/{ws['id']}/members",
        json={"organization_id": b.id, "can_assign": True},
        headers=a.h,
    )
    assert added.status_code == 200 and added.json()["organization_name"] == "Beta"
    catalog = (await client.get("/api/v1/catalog", headers=b.h)).json()
    assert [x["title"] for x in catalog["items"]] == ["Shared course"]
    assert (await client.get("/api/v1/catalog", headers=c.h)).json()["total"] == 0
    assert (await client.get(f"/api/v1/lessons/{lesson['id']}", headers=b.h)).status_code == 200
    emp, _ = await b.employee("beta-emp@example.com")
    assigned = await client.post(
        "/api/v1/assignments", json={"lesson_id": lesson["id"], "employee_ids": [emp["id"]]}, headers=b.h
    )
    assert assigned.status_code == 201 and len(assigned.json()) == 1
    # Beta can read but cannot write into the workspace
    denied = await client.post("/api/v1/lessons", json={"title": "x", "course_id": course["id"]}, headers=b.h)
    assert denied.status_code == 404

    invite = await client.post(
        f"/api/v1/workspaces/{ws['id']}/invite",
        json={"email": "admin@gamma.example", "organization_slug": c.slug},
        headers=a.h,
    )
    assert invite.status_code == 201 and "token" not in invite.json()
    assert (
        await client.post(f"/api/v1/workspaces/{ws['id']}/invite", json={"email": "x@y.zz"}, headers=b.h)
    ).status_code == 404
    raw = "known-token-for-test"
    async with get_sessionmaker()() as session:
        await session.execute(
            update(WorkspaceInvitation)
            .where(WorkspaceInvitation.id == invite.json()["id"])
            .values(token_hash=hash_token(raw))
        )
        await session.commit()
    assert (
        await client.post("/api/v1/workspaces/invitations/accept", json={"token": raw}, headers=b.h)
    ).status_code == 404
    accepted = await client.post("/api/v1/workspaces/invitations/accept", json={"token": raw}, headers=c.h)
    assert accepted.status_code == 200 and accepted.json()["organization_id"] == c.id
    assert (await client.get("/api/v1/catalog", headers=c.h)).json()["total"] == 1
    assert (
        await client.post("/api/v1/workspaces/invitations/accept", json={"token": raw}, headers=c.h)
    ).status_code == 404

    names = [w["name"] for w in (await client.get("/api/v1/workspaces", headers=b.h)).json()]
    assert names == ["Beta workspace", "Shared"]
    assert (await client.delete(f"/api/v1/workspaces/{ws['id']}", headers=b.h)).status_code == 404
    assert (await client.delete(f"/api/v1/workspaces/{ws['id']}", headers=a.h)).status_code == 204


async def test_notification_templates_and_email_pipeline(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    listed = (await client.get("/api/v1/notification-templates", headers=org.h)).json()
    assert [t["template_key"] for t in listed] == ["onboarding_invite", "assignment_created"]
    assert listed[0]["version"] == 0
    assert (await client.get("/api/v1/notification-templates/nope", headers=org.h)).status_code == 404

    url = "/api/v1/notification-templates/onboarding_invite"
    base = {
        "subject_template": "Join {{ organization_name }}",
        "body_text_template": "Go: {{ activation_url }}",
        "expected_version": 0,
    }
    bad_var = await client.put(
        url, json={**base, "body_text_template": "{{ activation_url }} {{ secret }}"}, headers=org.h
    )
    assert bad_var.status_code == 422 and bad_var.json()["errors"][0]["code"] == "INVALID_TEMPLATE_VARIABLES"
    missing = await client.put(url, json={**base, "body_text_template": "no link"}, headers=org.h)
    assert missing.json()["errors"][0]["code"] == "INVALID_TEMPLATE_VARIABLES"
    unsafe = await client.put(url, json={**base, "body_html_template": "<script>x</script>"}, headers=org.h)
    assert unsafe.json()["errors"][0]["code"] == "UNSAFE_HTML"
    unsafe_url = await client.put(
        url, json={**base, "body_html_template": '<a href="{{ activation_url }}">go</a>'}, headers=org.h
    )
    assert unsafe_url.json()["errors"][0]["code"] == "UNSAFE_URL"
    saved = await client.put(
        url,
        json={
            **base,
            "body_html_template": "<p>Hi <strong>{{ employee_first_name }}</strong> {{ activation_url }}</p>",
        },
        headers=org.h,
    )
    assert saved.status_code == 200 and saved.json()["version"] == 1
    stale = await client.put(url, json=base, headers=org.h)
    assert stale.status_code == 409
    preview = (await client.post(f"{url}/preview", json=base, headers=org.h)).json()
    assert preview["subject"] == "Join example_organization_name"

    await org.invite("<b>x</b>@example.com".replace("<b>", "").replace("</b>", ""), first_name="<i>Eve</i>")
    sent: list[EmailMessage] = []

    async def fake_send(message: EmailMessage) -> None:
        sent.append(message)

    settings = get_settings()
    assert await deliver_pending_emails(get_sessionmaker(), settings, fake_send) == 1
    message = sent[0]
    assert message["Subject"].startswith("Join ")
    text = message.get_body(("plain",)).get_content()
    assert f"{settings.public_base_url}/activate?token=" in text
    html = message.get_body(("html",)).get_content()
    assert "&lt;i&gt;Eve&lt;/i&gt;" in html  # values are HTML-escaped

    disabled = await client.put(url, json={**base, "expected_version": 1, "enabled": False}, headers=org.h)
    assert disabled.json()["enabled"] is False
    await org.invite("muted@example.com")
    async with get_sessionmaker()() as session:
        task = await session.scalar(select(EmailTask).where(EmailTask.recipient_email == "muted@example.com"))
        assert task.status == EmailStatus.suppressed

    async def failing(_: EmailMessage) -> None:
        raise OSError("smtp down")

    await client.put(url, json={**base, "expected_version": 2}, headers=org.h)
    await org.invite("retry@example.com")
    await deliver_pending_emails(get_sessionmaker(), settings, failing)
    async with get_sessionmaker()() as session:
        task = await session.scalar(select(EmailTask).where(EmailTask.recipient_email == "retry@example.com"))
        assert task.status == EmailStatus.pending and task.attempts == 1 and task.last_error == "smtp down"


async def test_audit_log_cursor_and_scope(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    hr = await org.department("HR")
    for i in range(3):
        await org.invite(f"s{i}@example.com", department_id=sales["id"])
    await org.invite("h@example.com", department_id=hr["id"])
    page1 = (await client.get("/api/v1/audit-log?limit=4", headers=org.h)).json()
    assert len(page1["items"]) == 4 and page1["next_cursor"]
    page2 = (
        await client.get(f"/api/v1/audit-log?limit=4&cursor={page1['next_cursor']}", headers=org.h)
    ).json()
    ids1 = {i["id"] for i in page1["items"]}
    assert not ids1 & {i["id"] for i in page2["items"]}
    assert (await client.get("/api/v1/audit-log?cursor=@@@", headers=org.h)).json()["errors"][0][
        "code"
    ] == "INVALID_CURSOR"
    actions = [
        i["action"] for i in (await client.get("/api/v1/audit-log?limit=100", headers=org.h)).json()["items"]
    ]
    assert actions.count("user.invited") == 4 and "organization.created" in actions

    manager, mh = await org.employee("boss@example.com", department_id=sales["id"])
    assert (await client.get("/api/v1/audit-log", headers=mh)).status_code == 403
    await client.post(
        f"/api/v1/employees/{manager['id']}/roles",
        json={"role_code": "department_manager", "department_id": sales["id"], "permissions": []},
        headers=org.h,
    )
    scoped = (await client.get(f"/api/v1/audit-log?department_id={sales['id']}&limit=100", headers=mh)).json()
    invited = [i for i in scoped["items"] if i["action"] == "user.invited"]
    assert len(invited) == 4  # 3 in Sales + the manager; HR is excluded
    assert all(i["request_id"] for i in scoped["items"])
    assert (await client.get(f"/api/v1/audit-log?department_id={hr['id']}", headers=mh)).status_code == 403
    analytics = await client.get(f"/api/v1/analytics/departments?department_id={sales['id']}", headers=mh)
    assert analytics.status_code == 200 and analytics.json()["active_employees"] == 1


async def test_outbox_publisher_and_clickhouse_rows(client: AsyncTestClient[Any]) -> None:
    await register(client)
    published: list[tuple[str, bytes, bytes]] = []

    async def fake_send(topic: str, *, value: bytes, key: bytes) -> None:
        published.append((topic, value, key))

    settings = get_settings()
    count = await publish_outbox_batch(get_sessionmaker(), settings, fake_send)
    assert count == len(published) > 0
    topic, value, key = published[0]
    env = json.loads(value)
    expected_key = env["organization_id"] or env["aggregate_id"]
    assert topic == "edtech.domain.events" and key.decode() == expected_key
    assert set(env) == {
        "event_id",
        "event_type",
        "event_version",
        "occurred_at",
        "actor_id",
        "organization_id",
        "workspace_id",
        "department_id",
        "aggregate_type",
        "aggregate_id",
        "payload",
    }
    row = clickhouse_row(env)
    assert row is not None and isinstance(row[0], uuid.UUID)
    assert clickhouse_row({"event_id": "garbage"}) is None
    assert await publish_outbox_batch(get_sessionmaker(), settings, fake_send) == 0

    await register(client, "Second")

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("kafka down")

    for _ in range(settings.kafka_outbox_max_attempts):
        await publish_outbox_batch(get_sessionmaker(), settings, broken)
    failed = [e for e in await events() if e.status == OutboxStatus.failed]
    assert failed and all(e.attempts == settings.kafka_outbox_max_attempts for e in failed)
    assert envelope(failed[0])["payload"] is not None


async def test_expire_overdue_assignments(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    lesson = await org.published_lesson()
    emp, eh = await org.employee("late@example.com")
    created = (
        await client.post(
            "/api/v1/assignments",
            json={"lesson_id": lesson["id"], "employee_ids": [emp["id"]]},
            headers=org.h,
        )
    ).json()
    attempt = (await client.post(f"/api/v1/assignments/{created[0]['id']}/attempts", headers=eh)).json()
    async with get_sessionmaker()() as session:
        await session.execute(update(Assignment).values(due_at=datetime(2000, 1, 1, tzinfo=UTC)))
        assert await expire_overdue(session) == 1
        await session.commit()
    assert (await client.get(f"/api/v1/assignments/{created[0]['id']}", headers=eh)).json()[
        "status"
    ] == "expired"
    assert (await client.get(f"/api/v1/attempts/{attempt['id']}/next-block", headers=eh)).status_code == 409
    assert len(await events("assignment.expired")) == 1


async def test_static_spa_serving(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "sw.js").write_text("self")
    (tmp_path / ".env").write_text("SECRET")
    settings = get_settings().model_copy(update={"static_dir": str(tmp_path)})
    async with AsyncTestClient(app=create_app(settings)) as c:
        index = await c.get("/")
        assert (
            index.status_code == 200 and "app" in index.text and index.headers["cache-control"] == "no-cache"
        )
        spa = await c.get("/lessons/123")
        assert spa.text == index.text
        asset = await c.get("/assets/app.js")
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert (await c.get("/assets/missing.js")).status_code == 404
        assert (await c.get("/.env")).status_code == 404
        assert (await c.get("/sw.js")).headers["service-worker-allowed"] == "/"
        assert (await c.get("/", headers={"If-None-Match": index.headers["etag"]})).status_code == 304
        api_404 = await c.get("/api/v1/does-not-exist")
        assert api_404.status_code == 404 and api_404.json()["code"] == "NOT_FOUND"
        assert (await c.get("/api/v1/health")).json() == {"status": "ok"}
