"""HTTP-level checks of the assistant endpoints (auth, 4xx before the stream, SSE).

Data is committed (the app uses its own DB sessions) and removed with its
organization afterwards.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from litestar.testing import AsyncTestClient
from pydantic import SecretStr
from sqlalchemy import delete

from app.ai import agent as agent_module
from app.assignments.models import Assignment
from app.auth.jwt_auth import create_access_token
from app.infrastructure.config import Settings
from app.infrastructure.db.engine import dispose_engine, get_session_factory
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.organizations.models import Organization
from app.users.models import User

from tests.test_ai_scenarios import ScriptedClient


def _auth(user: User) -> dict[str, str]:
    token = create_access_token(
        user_id=user.id, organization_id=user.organization_id,
        role_code=user.role_code, email=user.email,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def world(migrated_db):
    """A committed org with an admin, an employee and one lesson assigned to them."""
    factory = get_session_factory()
    async with factory() as s:
        org = Organization(name="Api Org", slug=f"api-{uuid.uuid4().hex[:10]}", status="active")
        s.add(org)
        await s.flush()
        admin = User(organization_id=org.id, email="a@api.local", first_name="A", last_name="Admin",
                     status="active", role_code="admin")
        emp = User(organization_id=org.id, email="e@api.local", first_name="E", last_name="Emp",
                   status="active", role_code="employee")
        s.add_all([admin, emp])
        await s.flush()
        lesson = await create_lesson(s, organization_id=org.id, actor_id=admin.id, title="Api lesson")
        await s.flush()
        await add_block(s, organization_id=org.id, actor_id=admin.id, lesson_id=lesson.id,
                        block_type="text", payload={"content": "<p>Body text</p>"})
        version = await publish_lesson(s, organization_id=org.id, actor_id=admin.id, lesson_id=lesson.id)
        s.add(Assignment(
            organization_id=org.id, employee_id=emp.id, lesson_id=lesson.id,
            lesson_version_id=version.id, assigned_by=admin.id, is_required=True,
            status="assigned", due_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await s.commit()
        data = dict(org=org.id, admin=admin, emp=emp, lesson=lesson.id)
    # The test client serves requests on its own event loop: drop connections
    # opened on this one so the app (and the cleanup below) open their own.
    await dispose_engine()
    yield data
    await dispose_engine()
    factory = get_session_factory()
    async with factory() as s:
        await s.execute(delete(Organization).where(Organization.id == data["org"]))
        await s.commit()


@pytest.fixture
async def client(world):
    from main import create_app

    async with AsyncTestClient(app=create_app()) as c:
        yield c


def _sse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    for chunk in body.replace("\r\n", "\n").strip().split("\n\n"):
        name, data = None, None
        for line in chunk.splitlines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
        if name:
            events.append((name, data))
    return events


class TestScenariosEndpoint:
    async def test_audience_filtering(self, client, world):
        admin = await client.get("/api/v1/ai/scenarios", headers=_auth(world["admin"]))
        assert admin.status_code == 200, admin.text
        emp = await client.get("/api/v1/ai/scenarios", headers=_auth(world["emp"]))
        admin_actions = {s["action_type"] for s in admin.json()["scenarios"]}
        emp_actions = {s["action_type"] for s in emp.json()["scenarios"]}
        assert emp_actions == {"lesson_qa", "lesson_summary", "practice", "recommend"}
        assert admin_actions == emp_actions | {
            "agent", "improve_text", "shorten_text", "generate_block", "analytics_qa",
        }
        assert admin.json()["generated_block_types"] == ["text", "question_single", "definition_card"]


class TestExecuteGuards:
    async def test_employee_cannot_run_admin_scenarios(self, client, world):
        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["emp"]),
            json={"action_type": "analytics_qa", "prompt": "who lags?"},
        )
        assert r.status_code == 403
        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["emp"]), json={"prompt": "delete everything"},
        )
        assert r.status_code == 403  # default action_type is the admin agent

    async def test_validation_and_scoping_errors_come_before_the_stream(self, client, world):
        emp = _auth(world["emp"])
        r = await client.post("/api/v1/ai/execute", headers=emp, json={"action_type": "lesson_summary"})
        assert r.status_code == 422
        r = await client.post(
            "/api/v1/ai/execute", headers=emp,
            json={"action_type": "lesson_summary", "lesson_id": str(uuid.uuid4())},
        )
        assert r.status_code == 404
        r = await client.post(
            "/api/v1/ai/execute", headers=emp,
            json={"action_type": "recommend", "model": "glm-5.3"},
        )
        assert r.status_code == 422
        r = await client.post(
            "/api/v1/ai/execute", headers=emp,
            json={"action_type": "recommend", "conversation_id": str(uuid.uuid4())},
        )
        assert r.status_code == 422
        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["admin"]),
            json={"action_type": "generate_block", "lesson_id": str(world["lesson"]), "prompt": "x"},
        )
        assert r.status_code == 422  # block_type missing
        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["admin"]), json={"action_type": "nope", "prompt": "x"},
        )
        assert r.status_code == 422

    async def test_attachments_only_for_admin_agent_and_generator(self, client, world):
        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["emp"]),
            data={"action_type": "lesson_qa", "prompt": "hi"},
            files=[("files", ("a.txt", b"hello", "text/plain"))],
        )
        assert r.status_code == 422
        assert r.json()["errors"][0]["code"] == "ATTACHMENTS_NOT_SUPPORTED"


class TestExecuteStream:
    async def test_recommend_streams_for_an_employee(self, client, world, monkeypatch):
        settings = Settings(_env_file=None, ai_api_key=SecretStr("k"))
        model_client = ScriptedClient(["Start with Api lesson: it is due tomorrow."])
        monkeypatch.setattr(agent_module, "get_settings", lambda: settings)
        monkeypatch.setattr(agent_module, "AIClient", lambda **kw: model_client)

        r = await client.post(
            "/api/v1/ai/execute", headers=_auth(world["emp"]),
            json={"action_type": "recommend", "prompt": "Что мне поучить дальше?"},
        )
        assert r.status_code == 201  # POST /ai/execute opens an SSE stream (unchanged)
        events = _sse_events(r.text)
        names = [n for n, _ in events]
        assert names[0] == "session_started" and names[-1] == "done"
        done = events[-1][1]
        assert [x["title"] for x in done["result"]["recommendations"]] == ["Api lesson"]

        # The author sees the chat; the admin does not.
        mine = await client.get("/api/v1/ai/sessions", headers=_auth(world["emp"]))
        assert [s["action_type"] for s in mine.json()["items"]] == ["recommend"]
        theirs = await client.get("/api/v1/ai/sessions", headers=_auth(world["admin"]))
        assert theirs.json()["items"] == []
        detail = await client.get(
            f"/api/v1/ai/sessions/{done['session_id']}", headers=_auth(world["admin"])
        )
        assert detail.status_code == 404


class TestProposalEndpoints:
    async def test_proposals_are_admin_only_and_tenant_scoped(self, client, world):
        pid = uuid.uuid4()
        for method, suffix in (("get", ""), ("post", "/apply"), ("post", "/reject")):
            r = await getattr(client, method)(f"/api/v1/ai/proposals/{pid}{suffix}", headers=_auth(world["emp"]))
            assert r.status_code == 403
            r = await getattr(client, method)(f"/api/v1/ai/proposals/{pid}{suffix}", headers=_auth(world["admin"]))
            assert r.status_code == 404

    async def test_editor_flow_over_http(self, client, world, monkeypatch):
        settings = Settings(_env_file=None, ai_api_key=SecretStr("k"))
        model_client = ScriptedClient([
            json.dumps({"term": "Quorum", "definition": "Minimum number of members to decide."})
        ])
        monkeypatch.setattr(agent_module, "get_settings", lambda: settings)
        monkeypatch.setattr(agent_module, "AIClient", lambda **kw: model_client)
        admin = _auth(world["admin"])

        r = await client.post(
            "/api/v1/ai/execute", headers=admin,
            json={
                "action_type": "generate_block", "lesson_id": str(world["lesson"]),
                "block_type": "definition_card", "prompt": "quorum",
            },
        )
        assert r.status_code == 201  # POST /ai/execute opens an SSE stream (unchanged)
        events = _sse_events(r.text)
        proposal = next(d for n, d in events if n == "proposal")
        assert proposal["status"] == "pending"

        got = await client.get(f"/api/v1/ai/proposals/{proposal['proposal_id']}", headers=admin)
        assert got.json()["payload"]["term"] == "Quorum"

        applied = await client.post(f"/api/v1/ai/proposals/{proposal['proposal_id']}/apply", headers=admin)
        assert applied.status_code == 200
        assert applied.json()["proposal"]["status"] == "applied"
        assert applied.json()["block"]["type"] == "definition_card"

        again = await client.post(f"/api/v1/ai/proposals/{proposal['proposal_id']}/apply", headers=admin)
        assert again.status_code == 409


class TestIndexEndpoints:
    async def test_index_management_is_admin_only(self, client, world):
        emp = _auth(world["emp"])
        assert (await client.get("/api/v1/ai/index", headers=emp)).status_code == 403
        assert (await client.post("/api/v1/ai/index/rebuild", headers=emp)).status_code == 403

    async def test_rebuild_needs_the_search_backend(self, client, world):
        admin = _auth(world["admin"])
        status = await client.get("/api/v1/ai/index", headers=admin)
        assert status.status_code == 200 and status.json()["enabled"] is False
        assert (await client.post("/api/v1/ai/index/rebuild", headers=admin)).status_code == 409

    async def test_rebuild_queues_only_the_own_company(self, client, world):
        from qdrant_client import AsyncQdrantClient

        from app.ai.rag.embeddings import HashEmbedder, set_embedder
        from app.ai.rag.store import QdrantStore, set_vector_store

        set_vector_store(QdrantStore(AsyncQdrantClient(location=":memory:"), "t", 64))
        set_embedder(HashEmbedder(64))
        try:
            admin = _auth(world["admin"])
            queued = await client.post("/api/v1/ai/index/rebuild", headers=admin)
            assert queued.status_code == 200 and queued.json() == {"enqueued": 1}  # the one lesson
            status = (await client.get("/api/v1/ai/index", headers=admin)).json()
            assert status["enabled"] is True and status["embedding"] == "hash:64"
            assert status["lessons"] == 1 and status["tasks_pending"] >= 1
        finally:
            set_vector_store(None)
            set_embedder(None)
