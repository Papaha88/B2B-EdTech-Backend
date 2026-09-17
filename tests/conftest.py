"""Shared fixtures: PostgreSQL-backed integration tests.

Integration tests run against a dedicated ``edtech_test`` database (created
and migrated automatically) and are skipped when PostgreSQL is not
reachable. Set ``TEST_DATABASE_URL`` to override the target.
"""

from __future__ import annotations

import os
import uuid

import pytest

# Must happen before any app import caches settings: env vars win over .env.
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://edtech:edtech@localhost:5432/edtech_test",
)
os.environ["DATABASE_URL"] = TEST_DB_URL

TEST_DB_URL_SYNC = TEST_DB_URL.replace("+asyncpg", "+psycopg2")
# Plain psycopg2 URLs (no SQLAlchemy dialect suffix) for direct connections.
TEST_DB_URL_PLAIN = TEST_DB_URL.replace("+asyncpg", "")
ADMIN_DB_URL_SYNC = TEST_DB_URL_PLAIN.rsplit("/", 1)[0] + "/postgres"


def _postgres_available() -> bool:
    try:
        import psycopg2

        conn = psycopg2.connect(ADMIN_DB_URL_SYNC, connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


PG_AVAILABLE = _postgres_available()


def _drop_database(cursor, name: str) -> None:
    cursor.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _create_database(name: str) -> None:
    import psycopg2

    conn = psycopg2.connect(ADMIN_DB_URL_SYNC)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            _drop_database(cursor, name)
            cursor.execute(f"CREATE DATABASE {name}")
    finally:
        conn.close()


def _run_migrations(revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    command.upgrade(cfg, revision)


@pytest.fixture(scope="session")
def migrated_db():
    """Create the test database, migrate and seed reference data."""
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL is not available; integration tests skipped")
    _create_database("edtech_test")
    _run_migrations("head")
    _seed_roles()
    yield
    import psycopg2

    conn = psycopg2.connect(ADMIN_DB_URL_SYNC)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            _drop_database(cursor, "edtech_test")
    finally:
        conn.close()


def _seed_roles() -> None:
    """Roles are normally seeded by organization registration (spec flow)."""
    import psycopg2

    conn = psycopg2.connect(TEST_DB_URL_PLAIN)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO roles (id, code, description, created_at, updated_at) "
                "VALUES (%s, 'admin', 'Organization administrator', now(), now()), "
                "(%s, 'employee', 'Employee learner', now(), now()) "
                "ON CONFLICT (code) DO NOTHING",
                (str(uuid.uuid4()), str(uuid.uuid4())),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
async def _dispose_engine_per_test():
    """Dispose the shared async engine after each test.

    Pooled asyncpg connections are bound to the test's event loop; without
    this, the next test's fresh loop fails with 'Event loop is closed'.
    """
    yield
    from app.infrastructure.db.engine import dispose_engine

    await dispose_engine()


@pytest.fixture
async def session(migrated_db):
    """Per-test session; writes are rolled back for isolation."""
    from app.infrastructure.db.engine import get_session_factory

    factory = get_session_factory()
    async with factory() as db_session:
        yield db_session
        await db_session.rollback()


@pytest.fixture
async def organization(session):
    from app.organizations.models import Organization

    org = Organization(name="Test Org", slug=f"test-{uuid4_hex()}", status="active")
    session.add(org)
    await session.flush()
    return org


@pytest.fixture
async def other_organization(session):
    from app.organizations.models import Organization

    org = Organization(name="Other Org", slug=f"other-{uuid4_hex()}", status="active")
    session.add(org)
    await session.flush()
    return org


@pytest.fixture
async def admin(session, organization):
    from app.users.models import User

    user = User(
        organization_id=organization.id,
        email=f"admin-{uuid4_hex()}@test.local",
        first_name="Admin",
        last_name="User",
        status="active",
        role_code="admin",
    )
    session.add(user)
    await session.flush()
    return user


def uuid4_hex() -> str:
    import uuid

    return uuid.uuid4().hex[:12]
