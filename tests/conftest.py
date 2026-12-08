import json
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select, text

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RATE_LIMIT_ATTEMPTS", "1000")
os.environ.setdefault("AI_API_KEY", "test-key")
os.environ.setdefault("AI_ATTACHMENT_STORAGE_PATH", "/tmp/ai-attachments")
os.environ.setdefault("AI_EMBEDDING_MODEL", "")  # tests never call a real embeddings API
os.environ.setdefault("LESSON_DOCUMENT_STORAGE_PATH", "/tmp/lesson-documents")
os.environ.setdefault("LESSON_VIDEO_STORAGE_PATH", "/tmp/lesson-videos")
os.environ.setdefault("KB_FILE_STORAGE_PATH", "/tmp/kb-files")
os.environ.setdefault("CLICKHOUSE_DATABASE", "edtech_analytics_test")
# tests talk to a fake Google (httpx.MockTransport), never to the real one
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "test-client-secret-value")
os.environ.setdefault("GOOGLE_REDIRECT_URI", "http://localhost:8000/calendar/google/callback")

from app.core.security import decrypt_secret  # noqa: E402
from app.db.models import EmailTask, EmailVerificationChallenge, OutboxEvent, User  # noqa: E402
from app.db.session import get_sessionmaker  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.ai_worker_process import Workers  # noqa: E402
from tests.fake_openai_provider import FakeProvider  # noqa: E402

KEEP_TABLES = {"roles", "plans", "alembic_version"}


@pytest.fixture(scope="session", autouse=True)
def migrated_db() -> None:
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)


@pytest.fixture(autouse=True)
async def clean_db(migrated_db: None) -> AsyncIterator[None]:
    yield
    async with get_sessionmaker()() as session:
        tables = (
            await session.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        ).all()
        targets = ", ".join(f'"{t}"' for t in tables if t not in KEEP_TABLES)
        await session.execute(text(f"TRUNCATE {targets} RESTART IDENTITY CASCADE"))
        await session.commit()


@pytest.fixture(scope="session")
def app() -> Any:
    return create_app()


@pytest.fixture
async def client(app: Any) -> AsyncIterator[AsyncTestClient[Any]]:
    async with AsyncTestClient(app=app) as c:
        yield c


@pytest.fixture
async def provider() -> AsyncIterator[FakeProvider]:
    fake = FakeProvider()
    await fake.start()
    yield fake
    await fake.close()


@pytest.fixture
async def workers(provider: FakeProvider, tmp_path: Path) -> AsyncIterator[Workers]:
    started = Workers(provider, tmp_path)
    yield started
    await started.close()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class Org:
    def __init__(self, client: AsyncTestClient[Any], data: dict[str, Any]) -> None:
        self.client = client
        self.id = data["organization"]["id"]
        self.slug = data["organization"]["slug"]
        self.token = data["access_token"]
        self.refresh = data["refresh_token"]
        self.h = bearer(self.token)

    async def invite(self, email: str, **extra: Any) -> dict[str, Any]:
        body = {"email": email, "first_name": "Emp", "last_name": email.split("@")[0], **extra}
        resp = await self.client.post("/api/v1/employees", json=body, headers=self.h)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def employee(self, email: str, **extra: Any) -> tuple[dict[str, Any], dict[str, str]]:
        """Invite + activate an employee; returns (user, auth headers)."""
        user = await self.invite(email, **extra)
        token = await onboarding_token(email)
        resp = await self.client.post("/api/v1/auth/activate", json={"token": token, "password": "Passw0rd!"})
        assert resp.status_code == 200, resp.text
        return user, bearer(resp.json()["access_token"])

    async def department(self, name: str, parent_id: str | None = None) -> dict[str, Any]:
        resp = await self.client.post(
            "/api/v1/departments", json={"name": name, "parent_id": parent_id}, headers=self.h
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def published_lesson(
        self, blocks: list[dict[str, Any]] | None = None, **extra: Any
    ) -> dict[str, Any]:
        resp = await self.client.post(
            "/api/v1/lessons", json={"title": "Lesson", "tags": ["Safety"], **extra}, headers=self.h
        )
        assert resp.status_code == 201, resp.text
        lesson = resp.json()
        for block in blocks or SAMPLE_BLOCKS:
            r = await self.client.post(f"/api/v1/lessons/{lesson['id']}/blocks", json=block, headers=self.h)
            assert r.status_code == 201, r.text
        r = await self.client.post(f"/api/v1/lessons/{lesson['id']}/publish", headers=self.h)
        assert r.status_code == 200, r.text
        return (await self.client.get(f"/api/v1/lessons/{lesson['id']}", headers=self.h)).json()


SAMPLE_BLOCKS: list[dict[str, Any]] = [
    {"type": "text", "payload": {"content": "<p>Hello <script>alert(1)</script><strong>world</strong></p>"}},
    {
        "type": "question_single",
        "payload": {"prompt": "2+2?", "options": {"a": "3", "b": "4"}, "correct_option_key": "b"},
    },
    {
        "type": "question_multiple",
        "payload": {
            "prompt": "Even numbers",
            "options": {"a": "1", "b": "2", "c": "4"},
            "correct_option_keys": ["c", "b"],
        },
    },
    {
        "type": "question_matching",
        "payload": {
            "prompt": "Match",
            "left_items": [{"key": "l1", "label": "Cat"}, {"key": "l2", "label": "Dog"}],
            "right_items": [{"key": "r1", "label": "Meow"}, {"key": "r2", "label": "Woof"}],
            "correct_pairs": {"l1": "r1", "l2": "r2"},
        },
    },
    {"type": "definition_card", "payload": {"term": "LMS", "definition": "Learning management system"}},
    {"type": "video_link", "payload": {"url": "https://www.youtube.com/watch?v=abc"}},
]


async def register(client: AsyncTestClient[Any], name: str = "Acme Corp", email: str | None = None) -> Org:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": name,
            "admin_email": email or f"admin-{uuid.uuid4().hex[:8]}@example.com",
            "admin_password": "Secret123",
            "admin_first_name": "Ada",
            "admin_last_name": "Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    registration = resp.json()
    assert registration["verification_required"] is True
    async with get_sessionmaker()() as session:
        challenge = await session.scalar(
            select(EmailVerificationChallenge)
            .join(User, User.id == EmailVerificationChallenge.user_id)
            .where(User.email == registration["email"], EmailVerificationChallenge.used_at.is_(None))
            .order_by(EmailVerificationChallenge.created_at.desc())
        )
        assert challenge is not None
        task = await session.scalar(
            select(EmailTask)
            .where(
                EmailTask.recipient_email == registration["email"], EmailTask.template == "email_verification"
            )
            .order_by(EmailTask.created_at.desc())
        )
        assert task is not None
        payload = json.loads(decrypt_secret(task.payload["secret_values"]) or "{}")
        code = payload["code"]
    verified = await client.post(
        "/api/v1/auth/verify-email", json={"email": registration["email"], "code": code}
    )
    assert verified.status_code == 200, verified.text
    return Org(client, verified.json())


async def onboarding_token(email: str) -> str:
    async with get_sessionmaker()() as session:
        task = await session.scalar(
            select(EmailTask)
            .where(EmailTask.recipient_email == email, EmailTask.template == "onboarding_invite")
            .order_by(EmailTask.created_at.desc())
        )
        assert task is not None
        secrets = json.loads(decrypt_secret(task.payload["secret_values"]) or "{}")
        return secrets["token"]


async def events(event_type: str | None = None) -> list[OutboxEvent]:
    async with get_sessionmaker()() as session:
        stmt = select(OutboxEvent).order_by(OutboxEvent.created_at)
        if event_type:
            stmt = stmt.where(OutboxEvent.event_type == event_type)
        return list(await session.scalars(stmt))
