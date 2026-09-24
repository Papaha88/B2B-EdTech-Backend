"""Integration tests for the department tree (PostgreSQL required).

Covers: migration backfill, tree CRUD, move semantics, advisory-lock
concurrency, tenant isolation, CSV path import, analytics rollups and
department-based assignment (spec §14).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.api.errors import (
    DepartmentArchivedError,
    DepartmentCycleError,
    DepartmentDepthExceededError,
    DepartmentLimitReachedError,
    DepartmentNameExistsError,
    DepartmentNotFoundError,
    DepartmentNotEmptyError,
    NotFoundError,
    ParentArchivedError,
)
from app.assignments.models import Assignment, Attempt
from app.assignments.service import create_assignments
from app.departments.models import Department
from app.departments.service import (
    archive_department,
    create_department,
    delete_department,
    get_department,
    get_department_scoped,
    get_subtree,
    get_tree,
    list_departments,
    list_subtree_employees,
    move_department,
    rename_department,
    resolve_department_path,
    restore_department,
)
from app.events.models import OutboxEvent
from app.lessons.models import Lesson, LessonVersion
from app.users.models import User
from app.users.service import (
    create_csv_import_job,
    invite_employee,
    list_employees,
    process_csv_import_job,
    update_employee,
)


async def _outbox_events(session, aggregate_id) -> list[OutboxEvent]:
    await session.flush()  # emit_event only adds to the session (autoflush=False)
    result = await session.execute(
        select(OutboxEvent).where(OutboxEvent.aggregate_id == aggregate_id)
    )
    return list(result.scalars())


async def _make_employee(session, org, email, department_id=None, status="active"):
    user = User(
        organization_id=org.id,
        email=email,
        first_name="Emp",
        last_name=email.split("@")[0],
        department_id=department_id,
        status=status,
        role_code="employee",
    )
    session.add(user)
    await session.flush()
    return user


# --- Migration ---


class TestMigrationBackfill:
    def test_backfill_makes_existing_departments_roots(self, tmp_path) -> None:
        """Old flat departments become active roots with path/depth set."""
        import psycopg2

        from tests.conftest import (
            ADMIN_DB_URL_SYNC,
            PG_AVAILABLE,
            _create_database,
            _drop_database,
            _run_migrations,
        )

        if not PG_AVAILABLE:
            pytest.skip("PostgreSQL is not available")
        import os

        from app.infrastructure.config import get_settings

        migrate_url = ADMIN_DB_URL_SYNC.rsplit("/", 1)[0] + "/edtech_test_migrate"
        _create_database("edtech_test_migrate")
        original_url = os.environ.get("DATABASE_URL")
        try:
            os.environ["DATABASE_URL"] = migrate_url.replace("postgresql://", "postgresql+asyncpg://")
            get_settings.cache_clear()
            _run_migrations("a1f3c7d9b2e4")  # pre-tree schema

            conn = psycopg2.connect(migrate_url)
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO organizations (name, slug, status, id, created_at, updated_at) "
                        "VALUES ('Mig', 'mig', 'active', %s, now(), now())",
                        (str(uuid.uuid4()),),
                    )
                    cur.execute(
                        "INSERT INTO departments (organization_id, name, id, created_at, updated_at) "
                        "VALUES ((SELECT id FROM organizations), 'Legacy', %s, now(), now())",
                        (str(uuid.uuid4()),),
                    )
            finally:
                conn.close()

            _run_migrations("head")

            conn = psycopg2.connect(migrate_url)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT id, path, depth, status, parent_id FROM departments")
                    row = cur.fetchone()
                    assert row is not None
                    dept_id, path, depth, status, parent_id = row
                    assert path == f"/{dept_id}/"
                    assert depth == 1
                    assert status == "active"
                    assert parent_id is None
            finally:
                conn.close()

            # Downgrade restores the flat schema
            from alembic import command
            from alembic.config import Config

            cfg = Config("alembic.ini")
            command.downgrade(cfg, "a1f3c7d9b2e4")
        finally:
            os.environ["DATABASE_URL"] = original_url
            get_settings.cache_clear()
            conn = psycopg2.connect(ADMIN_DB_URL_SYNC)
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    _drop_database(cur, "edtech_test_migrate")
            finally:
                conn.close()


# --- Tree structure ---


class TestTreeStructure:
    async def test_create_builds_path_and_depth(self, session, organization, admin) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            name="Engineering",
            parent_id=root.id,
        )
        grandchild = await create_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            name="Backend",
            parent_id=child.id,
        )
        assert root.path == f"/{root.id}/"
        assert root.depth == 1
        assert child.path == f"/{root.id}/{child.id}/"
        assert child.depth == 2
        assert grandchild.path == f"/{root.id}/{child.id}/{grandchild.id}/"
        assert grandchild.depth == 3
        events = await _outbox_events(session, root.id)
        assert any(e.event_type == "department.created" for e in events)

    async def test_sibling_name_uniqueness(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        with pytest.raises(DepartmentNameExistsError):
            await create_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                name="HQ",
            )
        # Same name under a different parent is allowed
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        child = await create_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            name="HQ",
            parent_id=other.id,
        )
        assert child.depth == 2

    async def test_rename_keeps_path_but_updates_event(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        renamed = await rename_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            department_id=root.id,
            name="Headquarters",
        )
        assert renamed.name == "Headquarters"
        assert renamed.path == f"/{root.id}/"  # path stores IDs, not names
        events = await _outbox_events(session, root.id)
        assert any(e.event_type == "department.updated" for e in events)

    async def test_depth_limit_enforced(self, session, organization, admin) -> None:
        parent = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="L0"
        )
        for i in range(1, 10):  # builds a chain of depth 10 (the max)
            parent = await create_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                name=f"L{i}",
                parent_id=parent.id,
            )
        assert parent.depth == 10
        with pytest.raises(DepartmentDepthExceededError):
            await create_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                name="L10",
                parent_id=parent.id,
            )

    async def test_org_limit_enforced(
        self, session, organization, admin, monkeypatch
    ) -> None:
        from app.infrastructure.config import get_settings

        monkeypatch.setattr(get_settings(), "departments_max_per_org", 2)
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="A"
        )
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="B"
        )
        with pytest.raises(DepartmentLimitReachedError):
            await create_department(
                session, organization_id=organization.id, actor_id=admin.id, name="C"
            )


# --- Move ---


class TestMoveSubtree:
    async def _build_tree(self, session, organization, admin):
        hq = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        eng = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Engineering", parent_id=hq.id,
        )
        backend = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Backend", parent_id=eng.id,
        )
        platform = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Platform", parent_id=backend.id,
        )
        ops = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        return hq, eng, backend, platform, ops

    async def test_move_rewrites_all_descendant_paths(
        self, session, organization, admin
    ) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        employee = await _make_employee(session, organization, "e@t.local", backend.id)

        moved = await move_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            department_id=eng.id,
            new_parent_id=ops.id,
        )
        assert moved.parent_id == ops.id
        assert moved.path == f"/{ops.id}/{eng.id}/"
        assert moved.depth == 2

        await session.refresh(backend)
        await session.refresh(platform)
        assert backend.path == f"/{ops.id}/{eng.id}/{backend.id}/"
        assert backend.depth == 3
        assert platform.path == f"/{ops.id}/{eng.id}/{backend.id}/{platform.id}/"
        assert platform.depth == 4

        # Employees stay bound to the moved nodes
        await session.refresh(employee)
        assert employee.department_id == backend.id

        events = await _outbox_events(session, eng.id)
        moved_events = [e for e in events if e.event_type == "department.moved"]
        assert len(moved_events) == 1
        assert moved_events[0].payload["affected_nodes"] == 3  # eng, backend, platform
        assert moved_events[0].payload["old_parent_id"] == str(hq.id)
        assert moved_events[0].payload["new_parent_id"] == str(ops.id)

    async def test_move_syncs_identity_map_objects(
        self, session, organization, admin
    ) -> None:
        """In-session subtree objects see rewritten paths right after move."""
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        await move_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            department_id=eng.id,
            new_parent_id=ops.id,
        )
        # No refresh: the service must sync the identity map itself
        assert backend.path == f"/{ops.id}/{eng.id}/{backend.id}/"
        assert backend.depth == 3
        assert platform.path == f"/{ops.id}/{eng.id}/{backend.id}/{platform.id}/"
        assert platform.depth == 4

    async def test_move_to_root(self, session, organization, admin) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        moved = await move_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            department_id=eng.id,
            new_parent_id=None,
        )
        assert moved.parent_id is None
        assert moved.path == f"/{eng.id}/"
        assert moved.depth == 1
        await session.refresh(backend)
        assert backend.path == f"/{eng.id}/{backend.id}/"

    async def test_move_into_own_descendant_rejected(
        self, session, organization, admin
    ) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        with pytest.raises(DepartmentCycleError):
            await move_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                department_id=hq.id,
                new_parent_id=platform.id,
            )

    async def test_move_into_itself_rejected(
        self, session, organization, admin
    ) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        with pytest.raises(DepartmentCycleError):
            await move_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                department_id=eng.id,
                new_parent_id=eng.id,
            )

    async def test_move_same_parent_is_noop(
        self, session, organization, admin
    ) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        before = eng.path
        moved = await move_department(
            session,
            organization_id=organization.id,
            actor_id=admin.id,
            department_id=eng.id,
            new_parent_id=hq.id,
        )
        assert moved.path == before
        events = await _outbox_events(session, eng.id)
        assert not any(e.event_type == "department.moved" for e in events)

    async def test_move_depth_exceeded_with_subtree_height(
        self, session, organization, admin
    ) -> None:
        hq, eng, backend, platform, ops = await self._build_tree(session, organization, admin)
        # eng subtree has height 3 (eng -> backend -> platform); moving it
        # under platform's level would exceed depth 10 only if the chain is
        # long enough - build a deep chain under ops first.
        parent = ops
        for i in range(8):  # ops chain depth 9
            parent = await create_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                name=f"Deep{i}",
                parent_id=parent.id,
            )
        # moving eng (height 3) under parent at depth 9 -> 10 + 2 > 10
        with pytest.raises(DepartmentDepthExceededError):
            await move_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                department_id=eng.id,
                new_parent_id=parent.id,
            )

    async def test_concurrent_moves_serialize(self, migrated_db) -> None:
        """Two parallel moves of the same node: advisory lock keeps paths consistent."""
        from app.infrastructure.db.engine import get_session_factory
        from app.organizations.models import Organization

        factory = get_session_factory()

        async def seed() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
            # This test commits across several real sessions, so seed data
            # must be committed too (the shared rollback session is not used).
            async with factory() as s:
                org = Organization(
                    name="Concurrent Org",
                    slug=f"conc-{uuid.uuid4().hex[:12]}",
                    status="active",
                )
                s.add(org)
                await s.flush()
                admin = User(
                    organization_id=org.id,
                    email=f"admin-{uuid.uuid4().hex[:8]}@t.local",
                    first_name="Admin",
                    last_name="User",
                    status="active",
                    role_code="admin",
                )
                s.add(admin)
                await s.flush()
                hq = await create_department(
                    s, organization_id=org.id, actor_id=admin.id, name="HQ"
                )
                eng = await create_department(
                    s, organization_id=org.id, actor_id=admin.id,
                    name="Engineering", parent_id=hq.id,
                )
                ops = await create_department(
                    s, organization_id=org.id, actor_id=admin.id, name="Ops"
                )
                sales = await create_department(
                    s, organization_id=org.id, actor_id=admin.id, name="Sales"
                )
                await s.commit()
                return org.id, admin.id, eng.id, ops.id, sales.id

        org_id, admin_id, eng_id, ops_id, sales_id = await seed()

        async def move_to(parent_id: uuid.UUID) -> None:
            async with factory() as s:
                await move_department(
                    s,
                    organization_id=org_id,
                    actor_id=admin_id,
                    department_id=eng_id,
                    new_parent_id=parent_id,
                )
                await s.commit()

        await asyncio.gather(move_to(ops_id), move_to(sales_id))

        async with factory() as s:
            eng = await s.get(Department, eng_id)
            assert eng is not None
            expected_parent = eng.parent_id
            assert expected_parent in (ops_id, sales_id)
            assert eng.path == f"/{expected_parent}/{eng_id}/"
            assert eng.depth == 2
            # Cleanup: cascades to departments and users (committed rows
            # must not leak into other tests)
            org = await s.get(Organization, org_id)
            if org is not None:
                await s.delete(org)
            await s.commit()


# --- Tenant isolation ---


class TestTenantIsolation:
    async def test_cross_tenant_access_is_404(
        self, session, organization, other_organization, admin
    ) -> None:
        own = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Own"
        )
        foreign = await create_department(
            session, organization_id=other_organization.id, actor_id=admin.id, name="Foreign"
        )
        with pytest.raises(NotFoundError):
            await get_department_scoped(
                session, organization_id=organization.id, department_id=foreign.id
            )
        with pytest.raises(NotFoundError):
            await create_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                name="Sneaky",
                parent_id=foreign.id,
            )
        with pytest.raises(NotFoundError):
            await move_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                department_id=own.id,
                new_parent_id=foreign.id,
            )
        with pytest.raises(NotFoundError):
            await delete_department(
                session,
                organization_id=organization.id,
                actor_id=admin.id,
                department_id=foreign.id,
            )

    async def test_tree_never_crosses_tenant(
        self, session, organization, other_organization, admin
    ) -> None:
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="A"
        )
        await create_department(
            session, organization_id=other_organization.id, actor_id=admin.id, name="B"
        )
        tree = await get_tree(session, organization_id=organization.id)
        assert len(tree) == 1
        assert tree[0]["department"][0].name == "A"


# --- Lifecycle: archive / restore / delete ---


class TestLifecycle:
    async def test_archive_hides_from_default_lists(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        visible, total = await list_departments(
            session, organization_id=organization.id, limit=50, offset=0
        )
        assert total == 1  # only the active child remains
        assert visible[0][0].id == child.id
        all_items, total_all = await list_departments(
            session, organization_id=organization.id, limit=50, offset=0,
            include_archived=True,
        )
        assert total_all == 2

    async def test_restore_requires_active_parent(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=child.id,
        )
        with pytest.raises(ParentArchivedError):
            await restore_department(
                session, organization_id=organization.id, actor_id=admin.id,
                department_id=child.id,
            )
        await restore_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        restored = await restore_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=child.id,
        )
        assert restored.status == "active"

    async def test_delete_empty_leaf(self, session, organization, admin) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        await delete_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        assert await session.get(Department, root.id) is None
        events = await _outbox_events(session, root.id)
        assert any(e.event_type == "department.deleted" for e in events)

    async def test_delete_non_empty_rejected(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        with pytest.raises(DepartmentNotEmptyError):
            await delete_department(
                session, organization_id=organization.id, actor_id=admin.id,
                department_id=root.id,
            )

        leaf = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Leaf"
        )
        await _make_employee(session, organization, "bound@t.local", leaf.id)
        with pytest.raises(DepartmentNotEmptyError):
            await delete_department(
                session, organization_id=organization.id, actor_id=admin.id,
                department_id=leaf.id,
            )


# --- Reads: tree, subtree, counters, employees ---


class TestReads:
    async def test_counters(self, session, organization, admin) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await _make_employee(session, organization, "a@t.local", root.id)
        await _make_employee(session, organization, "b@t.local", child.id)
        await _make_employee(session, organization, "free@t.local", None)

        _, counters = await get_department(
            session, organization_id=organization.id, department_id=root.id
        )
        assert counters.direct_employees == 1
        assert counters.subtree_employees == 2
        assert counters.children_count == 1

    async def test_tree_structure_and_order(self, session, organization, admin) -> None:
        root_b = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Beta"
        )
        root_a = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Alpha"
        )
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Zulu", parent_id=root_a.id,
        )
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Mike", parent_id=root_a.id,
        )
        tree = await get_tree(session, organization_id=organization.id)
        assert [node["department"][0].name for node in tree] == ["Alpha", "Beta"]
        alpha_children = tree[0]["children"]
        assert [c["department"][0].name for c in alpha_children] == ["Mike", "Zulu"]

    async def test_tree_too_large(self, session, organization, admin, monkeypatch) -> None:
        from app.api.errors import TreeTooLargeError
        from app.infrastructure.config import get_settings

        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="A"
        )
        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="B"
        )
        # Simulate a limit lowered below the existing node count
        monkeypatch.setattr(get_settings(), "departments_max_per_org", 1)
        with pytest.raises(TreeTooLargeError):
            await get_tree(session, organization_id=organization.id)

    async def test_subtree_employees(self, session, organization, admin) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        await _make_employee(session, organization, "root@t.local", root.id)
        in_child = await _make_employee(session, organization, "child@t.local", child.id)
        await _make_employee(session, organization, "elsewhere@t.local", other.id)
        await _make_employee(session, organization, "none@t.local", None)

        employees, total = await list_subtree_employees(
            session, organization_id=organization.id, department_id=root.id,
            limit=10, offset=0,
        )
        assert total == 2
        assert {e.email for e in employees} == {"root@t.local", "child@t.local"}

        subtree, subtree_total = await get_subtree(
            session, organization_id=organization.id, department_id=root.id,
            limit=10, offset=0,
        )
        assert subtree_total == 2
        assert {d.id for d, _ in subtree} == {root.id, child.id}


# --- Employees integration ---


class TestEmployeeDepartmentBinding:
    async def test_invite_with_department_id_and_path(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        user, _ = await invite_employee(
            session, organization_id=organization.id, actor_id=admin.id,
            email="id@t.local", first_name="A", last_name="B",
            department_id=child.id,
        )
        assert user.department_id == child.id
        assert user.status == "active"
        from app.auth.security import verify_password

        assert user.password_hash is not None
        assert verify_password("12345678z", user.password_hash)

        # Path string creates the branch
        user2, _ = await invite_employee(
            session, organization_id=organization.id, actor_id=admin.id,
            email="path@t.local", first_name="A", last_name="B",
            department="HQ/Eng",
        )
        assert user2.department_id == child.id  # resolved to the same node

        # department_id wins when both are provided
        user3, _ = await invite_employee(
            session, organization_id=organization.id, actor_id=admin.id,
            email="both@t.local", first_name="A", last_name="B",
            department="Nonexistent/Path", department_id=child.id,
        )
        assert user3.department_id == child.id

    async def test_invite_with_archived_department_rejected(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        with pytest.raises(DepartmentArchivedError):
            await invite_employee(
                session, organization_id=organization.id, actor_id=admin.id,
                email="x@t.local", first_name="A", last_name="B",
                department_id=root.id,
            )

    async def test_update_employee_department_and_event(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        employee = await _make_employee(session, organization, "move@t.local", root.id)

        updated = await update_employee(
            session, organization_id=organization.id, actor_id=admin.id,
            employee_id=employee.id, fields={"department_id": other.id},
        )
        assert updated.department_id == other.id
        events = await _outbox_events(session, employee.id)
        change_events = [
            e for e in events if e.event_type == "user.department_changed"
        ]
        assert len(change_events) == 1
        assert change_events[0].payload["old_department_id"] == str(root.id)
        assert change_events[0].payload["new_department_id"] == str(other.id)
        assert change_events[0].department_id == other.id

        # null unbinds
        updated = await update_employee(
            session, organization_id=organization.id, actor_id=admin.id,
            employee_id=employee.id, fields={"department_id": None},
        )
        assert updated.department_id is None

    async def test_list_employees_subtree_filter(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        await _make_employee(session, organization, "a@t.local", root.id)
        await _make_employee(session, organization, "b@t.local", child.id)
        await _make_employee(session, organization, "c@t.local", other.id)
        await _make_employee(session, organization, "d@t.local", None)

        employees, total = await list_employees(
            session, organization_id=organization.id, limit=10, offset=0,
            department_id=root.id,
        )
        assert total == 2
        assert {e.email for e in employees} == {"a@t.local", "b@t.local"}

        # No filter: everyone (4 employees + the admin fixture user)
        _, total_all = await list_employees(
            session, organization_id=organization.id, limit=10, offset=0
        )
        assert total_all == 5


# --- CSV import ---


class TestCsvImportPaths:
    async def _import(self, session, organization, admin, content: bytes):
        job = await create_csv_import_job(
            session, organization_id=organization.id, actor_id=admin.id,
            filename="import.csv", content=content,
        )
        return await process_csv_import_job(session, job_id=job.id)

    async def test_path_import_creates_branch_and_is_idempotent(
        self, session, organization, admin
    ) -> None:
        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@t.local,Ann,Lee,Dev,HQ/Engineering/Backend\n"
            b"b@t.local,Bo,Lee,,HQ/Engineering/Frontend\n"
        )
        job = await self._import(session, organization, admin, content)
        assert job.status == "completed"
        assert job.created_rows == 2

        # Repeat import: no duplicate departments, users skipped
        job2 = await self._import(session, organization, admin, content)
        assert job2.status == "completed_with_errors"
        assert job2.created_rows == 0
        departments, total = await list_departments(
            session, organization_id=organization.id, limit=50, offset=0
        )
        assert total == 4  # HQ, Engineering, Backend, Frontend - no dupes

    async def test_auto_create_disabled_row_error(
        self, session, organization, admin, monkeypatch
    ) -> None:
        from app.infrastructure.config import get_settings

        monkeypatch.setattr(get_settings(), "csv_auto_create_departments", False)
        job = await self._import(
            session, organization, admin,
            b"email,first_name,last_name,position,department\n"
            b"a@t.local,Ann,Lee,,Missing/Dept\n",
        )
        assert job.status == "completed_with_errors"
        from app.users.models import CsvImportError

        await session.flush()
        errors = list(
            (
                await session.execute(
                    select(CsvImportError).where(CsvImportError.job_id == job.id)
                )
            ).scalars()
        )
        assert any(e.error_code == "DEPARTMENT_NOT_FOUND" for e in errors)

    async def test_limit_exhaustion_is_row_error(
        self, session, organization, admin, monkeypatch
    ) -> None:
        from app.infrastructure.config import get_settings

        monkeypatch.setattr(get_settings(), "departments_max_per_org", 1)
        job = await self._import(
            session, organization, admin,
            b"email,first_name,last_name,position,department\n"
            b"a@t.local,Ann,Lee,,A/B\n",  # needs 2 nodes, limit is 1
        )
        assert job.status == "completed_with_errors"
        from app.users.models import CsvImportError

        await session.flush()
        errors = list(
            (
                await session.execute(
                    select(CsvImportError).where(CsvImportError.job_id == job.id)
                )
            ).scalars()
        )
        assert any(e.error_code == "DEPARTMENT_LIMIT_REACHED" for e in errors)

    async def test_resolve_path_archived_match_not_found(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        with pytest.raises(DepartmentNotFoundError):
            await resolve_department_path(
                session, organization_id=organization.id, path="HQ"
            )


# --- Analytics ---


class TestAnalyticsRollups:
    async def _published_lesson(self, session, organization):
        lesson = Lesson(
            organization_id=organization.id, title="L", status="published"
        )
        session.add(lesson)
        await session.flush()
        version = LessonVersion(
            lesson_id=lesson.id, version_number=1, status="published", title="L"
        )
        session.add(version)
        await session.flush()
        lesson.current_version_id = version.id
        await session.flush()
        return lesson

    async def test_departments_rollup_and_unassigned(
        self, session, organization, admin
    ) -> None:
        from app.analytics.service import departments_rollup

        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        lesson = await self._published_lesson(session, organization)

        in_child = await _make_employee(session, organization, "a@t.local", child.id)
        in_other = await _make_employee(session, organization, "b@t.local", other.id)
        unassigned = await _make_employee(session, organization, "c@t.local", None)

        await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, employee_ids=[in_child.id, in_other.id, unassigned.id],
            due_at=None, is_required=False,
        )
        # complete one attempt for the child employee
        assignment = (
            await session.execute(
                select(Assignment).where(Assignment.employee_id == in_child.id)
            )
        ).scalar_one()
        assignment.status = "completed"
        session.add(
            Attempt(
                assignment_id=assignment.id,
                employee_id=in_child.id,
                lesson_version_id=assignment.lesson_version_id,
                status="completed",
                progress_percent=100,
                score_percent=80,
            )
        )
        await session.flush()

        rollup = await departments_rollup(session, organization_id=organization.id)
        by_name = {row["name"]: row for row in rollup["departments"]}
        assert set(by_name) == {"HQ", "Ops"}
        assert by_name["HQ"]["active_employees"] == 1
        assert by_name["HQ"]["assignments"] == 1
        assert by_name["HQ"]["completed"] == 1
        assert by_name["HQ"]["average_score_percent"] == 80.0
        assert by_name["Ops"]["active_employees"] == 1
        assert by_name["Ops"]["completed"] == 0

        unassigned_row = rollup["unassigned"]
        # the unassigned employee + the admin fixture user (no department)
        assert unassigned_row["active_employees"] == 2
        assert unassigned_row["assignments"] == 1

    async def test_rollup_includes_archived_branch_employees(
        self, session, organization, admin
    ) -> None:
        """Employees in archived branches still roll up under their root."""
        from app.analytics.service import departments_rollup

        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await _make_employee(session, organization, "arch@t.local", child.id)
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=child.id,
        )
        rollup = await departments_rollup(session, organization_id=organization.id)
        by_name = {row["name"]: row for row in rollup["departments"]}
        assert by_name["HQ"]["active_employees"] == 1  # not lost
        # only the admin fixture user (no department) is unassigned
        assert rollup["unassigned"]["active_employees"] == 1

    async def test_department_rollup_with_children_breakdown(
        self, session, organization, admin
    ) -> None:
        from app.analytics.service import department_rollup

        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await _make_employee(session, organization, "a@t.local", root.id)
        await _make_employee(session, organization, "b@t.local", child.id)

        rollup = await department_rollup(
            session, organization_id=organization.id, department_id=root.id
        )
        assert rollup["active_employees"] == 2
        children = {c["name"]: c for c in rollup["children"]}
        assert children["Eng"]["active_employees"] == 1

    async def test_employees_report_csv_contains_department_path(
        self, session, organization, admin
    ) -> None:
        from app.analytics.service import employees_report_csv

        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        await _make_employee(session, organization, "a@t.local", child.id)
        await _make_employee(session, organization, "b@t.local", None)

        csv_content = await employees_report_csv(
            session, organization_id=organization.id
        )
        lines = csv_content.strip().splitlines()
        assert lines[0].split(",")[2] == "department_path"
        assert any("HQ/Eng" in line for line in lines[1:])

    async def test_admin_dashboard_counts_departments(
        self, session, organization, admin
    ) -> None:
        from app.analytics.service import admin_dashboard

        await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        archived = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Old"
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=archived.id,
        )
        dashboard = await admin_dashboard(session, organization_id=organization.id)
        assert dashboard["departments"] == 1  # active only


# --- Assignment by department (stage 2) ---


class TestAssignmentByDepartment:
    async def _published_lesson(self, session, organization):
        lesson = Lesson(
            organization_id=organization.id, title="L", status="published"
        )
        session.add(lesson)
        await session.flush()
        version = LessonVersion(
            lesson_id=lesson.id, version_number=1, status="published", title="L"
        )
        session.add(version)
        await session.flush()
        lesson.current_version_id = version.id
        await session.flush()
        return lesson

    async def test_department_expands_to_snapshot(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        child = await create_department(
            session, organization_id=organization.id, actor_id=admin.id,
            name="Eng", parent_id=root.id,
        )
        other = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="Ops"
        )
        lesson = await self._published_lesson(session, organization)
        in_child = await _make_employee(session, organization, "a@t.local", child.id)
        in_root = await _make_employee(session, organization, "b@t.local", root.id)
        in_other = await _make_employee(session, organization, "c@t.local", other.id)
        pending = await _make_employee(
            session, organization, "p@t.local", child.id, status="pending"
        )

        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, department_ids=[root.id],
            due_at=None, is_required=False,
        )
        assigned_ids = {a.employee_id for a in created}
        # Active subtree employees only: pending and other-department excluded
        assert assigned_ids == {in_child.id, in_root.id}
        assert pending.id not in assigned_ids
        assert in_other.id not in assigned_ids

        events = [
            e
            for e in await _outbox_events(session, root.id)
            if e.event_type == "assignment.created"
        ]
        # events are per-assignment aggregate; check payload via any event
        all_created = list(
            (
                await session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "assignment.created"
                    )
                )
            ).scalars()
        )
        with_source = [
            e for e in all_created if "source_department_id" in e.payload
        ]
        assert len(with_source) == 2
        assert all(
            e.payload["source_department_id"] == str(root.id) for e in with_source
        )

    async def test_empty_department_ids_rejected(self, session, organization, admin) -> None:
        """Direct service call with an empty list fails cleanly, not via or_()."""
        lesson = await self._published_lesson(session, organization)
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            await create_assignments(
                session, organization_id=organization.id, actor_id=admin.id,
                lesson_id=lesson.id, department_ids=[],
                due_at=None, is_required=False,
            )

    async def test_archived_department_rejected(
        self, session, organization, admin
    ) -> None:
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        await archive_department(
            session, organization_id=organization.id, actor_id=admin.id,
            department_id=root.id,
        )
        lesson = await self._published_lesson(session, organization)
        with pytest.raises(DepartmentArchivedError):
            await create_assignments(
                session, organization_id=organization.id, actor_id=admin.id,
                lesson_id=lesson.id, department_ids=[root.id],
                due_at=None, is_required=False,
            )

    async def test_too_many_expanded_employees(
        self, session, organization, admin, monkeypatch
    ) -> None:
        import app.assignments.service as assignment_service

        monkeypatch.setattr(assignment_service, "MAX_ASSIGNED_EMPLOYEES", 2)
        root = await create_department(
            session, organization_id=organization.id, actor_id=admin.id, name="HQ"
        )
        lesson = await self._published_lesson(session, organization)
        for i in range(3):
            await _make_employee(session, organization, f"e{i}@t.local", root.id)
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            await create_assignments(
                session, organization_id=organization.id, actor_id=admin.id,
                lesson_id=lesson.id, department_ids=[root.id],
                due_at=None, is_required=False,
            )
        assert exc_info.value.errors[0]["code"] == "TOO_MANY_EMPLOYEES"
