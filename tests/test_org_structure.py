from typing import Any

from litestar.testing import AsyncTestClient
from sqlalchemy import select

from app.db.models import CsvImportJob
from app.db.session import get_sessionmaker
from app.domains.users.csv_import import process_job
from tests.conftest import events, register


async def test_department_tree_rules(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    hq = await org.department("HQ")
    eng = await org.department("Engineering", hq["id"])
    backend = await org.department("Backend", eng["id"])
    assert backend["depth"] == 3 and backend["path"] == f"/{hq['id']}/{eng['id']}/{backend['id']}/"

    dup = await client.post(
        "/api/v1/departments", json={"name": "engineering", "parent_id": hq["id"]}, headers=org.h
    )
    assert dup.status_code == 409 and dup.json()["code"] == "DEPARTMENT_NAME_EXISTS"

    cycle = await client.post(
        f"/api/v1/departments/{hq['id']}/move", json={"new_parent_id": backend["id"]}, headers=org.h
    )
    assert cycle.status_code == 409 and cycle.json()["code"] == "DEPARTMENT_CYCLE"

    moved = await client.post(
        f"/api/v1/departments/{eng['id']}/move", json={"new_parent_id": None}, headers=org.h
    )
    assert (
        moved.status_code == 200 and moved.json()["depth"] == 1 and moved.json()["path"] == f"/{eng['id']}/"
    )
    sub = (await client.get(f"/api/v1/departments/{eng['id']}/subtree", headers=org.h)).json()
    assert [d["name"] for d in sub["items"]] == ["Engineering", "Backend"]
    assert sub["items"][1]["path"] == f"/{eng['id']}/{backend['id']}/" and sub["items"][1]["depth"] == 2

    user = await org.invite("dev@example.com", department_id=backend["id"])
    assert user["department_path"] == "Engineering/Backend"
    node = (await client.get(f"/api/v1/departments/{eng['id']}", headers=org.h)).json()
    assert node["subtree_employees"] == 1 and node["direct_employees"] == 0 and node["children_count"] == 1

    not_empty = await client.delete(f"/api/v1/departments/{backend['id']}", headers=org.h)
    assert not_empty.status_code == 409 and not_empty.json()["code"] == "DEPARTMENT_NOT_EMPTY"

    archived = await client.post(f"/api/v1/departments/{eng['id']}/archive", headers=org.h)
    assert archived.json()["status"] == "archived"
    tree = (await client.get("/api/v1/departments/tree", headers=org.h)).json()
    assert sorted(n["department"]["name"] for n in tree) == ["Backend", "HQ"]  # active child lifted to root
    child = await client.post(
        "/api/v1/departments", json={"name": "X", "parent_id": eng["id"]}, headers=org.h
    )
    assert child.status_code == 409 and child.json()["code"] == "PARENT_ARCHIVED"
    bad_move = await client.post(
        f"/api/v1/departments/{hq['id']}/move", json={"new_parent_id": eng["id"]}, headers=org.h
    )
    assert bad_move.json()["code"] == "PARENT_ARCHIVED"
    attach = await client.patch(
        f"/api/v1/employees/{user['id']}", json={"department_id": eng["id"]}, headers=org.h
    )
    assert attach.status_code == 409 and attach.json()["code"] == "DEPARTMENT_ARCHIVED"
    restored = await client.post(f"/api/v1/departments/{eng['id']}/restore", headers=org.h)
    assert restored.json()["status"] == "active"

    renamed = await client.patch(
        f"/api/v1/departments/{hq['id']}", json={"name": "Head Office"}, headers=org.h
    )
    assert renamed.json()["name"] == "Head Office"
    listing = (await client.get("/api/v1/departments?search=office", headers=org.h)).json()
    assert listing["total"] == 1

    empty = await org.department("Empty")
    assert (await client.delete(f"/api/v1/departments/{empty['id']}", headers=org.h)).status_code == 204
    assert {e.event_type for e in await events()} >= {
        "department.created",
        "department.moved",
        "department.archived",
        "department.updated",
        "department.deleted",
    }


async def test_department_depth_limit(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    parent = None
    for i in range(10):
        parent = await org.department(f"L{i}", parent["id"] if parent else None)
    r = await client.post(
        "/api/v1/departments", json={"name": "too deep", "parent_id": parent["id"]}, headers=org.h
    )
    assert r.status_code == 422 and r.json()["code"] == "DEPARTMENT_DEPTH_EXCEEDED"


async def test_employee_management_and_department_path(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    created = await org.invite("a@example.com", department="HQ/Sales/EMEA")
    assert created["department_path"] == "HQ/Sales/EMEA"
    again = await org.invite("b@example.com", department="hq/sales")
    assert again["department_path"] == "HQ/Sales"
    dup = await client.post(
        "/api/v1/employees",
        json={"email": "A@example.com", "first_name": "x", "last_name": "y"},
        headers=org.h,
    )
    assert dup.status_code == 409
    bad = await client.post(
        "/api/v1/employees",
        json={"email": "c@example.com", "first_name": "x", "last_name": "y", "department": "HQ//X"},
        headers=org.h,
    )
    assert bad.status_code == 422 and bad.json()["code"] == "DEPARTMENT_PATH_INVALID"

    page = (await client.get("/api/v1/employees?limit=2", headers=org.h)).json()
    assert page["total"] == 3 and len(page["items"]) == 2

    detach = await client.patch(
        f"/api/v1/employees/{created['id']}", json={"department_id": None}, headers=org.h
    )
    assert detach.json()["department_id"] is None
    keep = await client.patch(f"/api/v1/employees/{again['id']}", json={"position": "Lead"}, headers=org.h)
    assert keep.json()["department_path"] == "HQ/Sales" and keep.json()["position"] == "Lead"
    changed = await events("user.department_changed")
    assert len(changed) == 1 and changed[0].payload["employee_id"] == created["id"]

    assert (await client.delete(f"/api/v1/employees/{created['id']}", headers=org.h)).status_code == 204
    assert (await client.get(f"/api/v1/employees/{created['id']}", headers=org.h)).status_code == 404


async def test_plan_limit(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    for i in range(9):  # admin + 9 = 10 seats on the free plan
        await org.invite(f"u{i}@example.com")
    r = await client.post(
        "/api/v1/employees",
        json={"email": "over@example.com", "first_name": "x", "last_name": "y"},
        headers=org.h,
    )
    assert r.status_code == 409 and r.json()["code"] == "PLAN_LIMIT_REACHED"


async def test_free_plan_reports_ten_seats(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    r = await client.get("/api/v1/subscription", headers=org.h)
    assert r.status_code == 200, r.text
    assert r.json()["plan_code"] == "free" and r.json()["max_employees"] == 10


async def test_blocked_users_free_a_seat_and_unblock_respects_the_limit(
    client: AsyncTestClient[Any],
) -> None:
    org = await register(client)
    invited = [await org.invite(f"u{i}@example.com") for i in range(9)]
    url = f"/api/v1/employees/{invited[0]['id']}"
    assert (await client.patch(url, json={"status": "blocked"}, headers=org.h)).status_code == 200

    replacement = await org.invite("replacement@example.com")
    assert replacement["email"] == "replacement@example.com"

    r = await client.patch(url, json={"status": "active"}, headers=org.h)
    assert r.status_code == 409 and r.json()["code"] == "PLAN_LIMIT_REACHED"


async def test_delegated_roles_and_scoped_access(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    emea = await org.department("EMEA", sales["id"])
    hr = await org.department("HR")
    manager, mh = await org.employee("manager@example.com", department_id=sales["id"])
    await org.invite("rep@example.com", department_id=emea["id"])
    await org.invite("hr@example.com", department_id=hr["id"])

    url = f"/api/v1/employees/{manager['id']}/roles"
    assert (await client.post(url, json={"role_code": "admin"}, headers=org.h)).json()["errors"][0][
        "code"
    ] == "ROLE_NOT_ASSIGNABLE"
    assert (await client.post(url, json={"role_code": "department_manager"}, headers=org.h)).json()["errors"][
        0
    ]["code"] == "SCOPE_REQUIRED"
    r = await client.post(
        url,
        json={
            "role_code": "department_manager",
            "department_id": sales["id"],
            "permissions": ["lessons:manage"],
        },
        headers=org.h,
    )
    assert r.json()["errors"][0]["code"] == "UNKNOWN_PERMISSION"
    grant = {
        "role_code": "department_manager",
        "department_id": sales["id"],
        "permissions": ["assignments:create:department"],
    }
    r1 = await client.post(url, json=grant, headers=org.h)
    r2 = await client.post(url, json=grant, headers=org.h)
    assert r1.status_code == 201 and r1.json() == r2.json()
    assert len(await events("user.role_assigned")) == 1
    assert (await events("user.role_assigned"))[0].payload["employee_id"] == manager["id"]
    assert len((await client.get(url, headers=org.h)).json()) == 1

    # manager sees only their subtree
    assert (await client.get("/api/v1/employees", headers=mh)).status_code == 403
    scoped = (await client.get(f"/api/v1/employees?department_id={sales['id']}", headers=mh)).json()
    assert sorted(u["email"] for u in scoped["items"]) == ["manager@example.com", "rep@example.com"]
    assert (await client.get(f"/api/v1/employees?department_id={hr['id']}", headers=mh)).status_code == 403
    nested = await client.get(f"/api/v1/employees?department_id={emea['id']}", headers=mh)
    assert nested.status_code == 200 and nested.json()["total"] == 1

    revoke = await client.delete(f"{url}/department_manager?department_id={sales['id']}", headers=org.h)
    assert revoke.status_code == 204
    assert (await client.get(f"/api/v1/employees?department_id={sales['id']}", headers=mh)).status_code == 403
    assert (
        await client.delete(f"{url}/department_manager?department_id={sales['id']}", headers=org.h)
    ).status_code == 404


async def test_me_reports_roles_permissions_and_grants(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    emea = await org.department("EMEA", sales["id"])
    employee, eh = await org.employee("lead@example.com", department_id=emea["id"])
    workspace = (await client.post("/api/v1/workspaces", json={"name": "Partners"}, headers=org.h)).json()

    admin = (await client.get("/api/v1/me", headers=org.h)).json()
    assert admin["roles"] == ["admin"] and admin["permissions"] == ["*"] and admin["grants"] == []

    plain = (await client.get("/api/v1/me", headers=eh)).json()
    assert plain["roles"] == ["employee"] and plain["grants"] == []
    assert plain["permissions"] == ["assignments:read:self", "lessons:take", "profile:read:self"]
    assert plain["department_path"] == "Sales/EMEA"

    url = f"/api/v1/employees/{employee['id']}/roles"
    for grant in (
        {"role_code": "observer", "workspace_id": workspace["id"]},
        {"role_code": "methodist", "permissions": ["notification_templates:manage"]},
        {
            "role_code": "department_manager",
            "department_id": emea["id"],
            "permissions": ["assignments:create:department"],
        },
    ):
        assert (await client.post(url, json=grant, headers=org.h)).status_code == 201

    me = (await client.get("/api/v1/me", headers=eh)).json()
    assert me["role_code"] == "employee"
    assert me["roles"] == ["department_manager", "employee", "methodist", "observer"]
    assert me["permissions"] == plain["permissions"]  # the primary role's own, unscoped permissions
    manager, methodist, observer = me["grants"]
    assert manager == {
        "role_code": "department_manager",
        "department_id": emea["id"],
        "department_path": "Sales/EMEA",
        "workspace_id": None,
        "workspace_name": None,
        "permissions": [
            "analytics:read:department",
            "assignments:create:department",
            "assignments:read:department",
            "audit:read:department",
            "employees:read:department",
        ],
    }
    assert methodist["role_code"] == "methodist" and methodist["department_id"] is None
    assert methodist["permissions"] == [
        "courses:manage",
        "courses:read",
        "kb:spaces:create",
        "lessons:manage",
        "lessons:publish",
        "notification_templates:manage",
    ]
    assert observer["workspace_id"] == workspace["id"] and observer["workspace_name"] == "Partners"
    assert observer["permissions"] == ["analytics:read", "assignments:read", "courses:read"]

    patched = await client.patch("/api/v1/me", json={"position": "Team lead"}, headers=eh)
    assert patched.status_code == 200 and patched.json()["position"] == "Team lead"
    assert patched.json()["grants"] == me["grants"] and patched.json()["roles"] == me["roles"]

    # other people's grants stay admin-only: the employee card does not carry them
    card = (await client.get(f"/api/v1/employees/{employee['id']}", headers=org.h)).json()
    assert "grants" not in card and "permissions" not in card

    assert (await client.delete(f"{url}/methodist", headers=org.h)).status_code == 204
    after = (await client.get("/api/v1/me", headers=eh)).json()
    assert after["roles"] == ["department_manager", "employee", "observer"]
    assert [g["role_code"] for g in after["grants"]] == ["department_manager", "observer"]


async def test_csv_import(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    await org.invite("existing@example.com")
    csv_body = (
        "﻿email,first_name,last_name,position,department\n"
        "one@example.com,One,Uno,Dev,HQ/Engineering\n"
        "two@example.com,Two,Dos,,\n"
        "two@example.com,Two,Dos,,\n"
        "bad-email,Bad,Row,,\n"
        "existing@example.com,Ex,Isting,,\n"
        "three@example.com,,Tres,,\n"
        "four@example.com,Four,Cuatro,,HQ//Broken\n"
    ).encode()
    r = await client.post(
        "/api/v1/employees/imports", files={"file": ("staff.csv", csv_body, "text/csv")}, headers=org.h
    )
    assert r.status_code == 201, r.text
    job_id = r.json()["id"]
    assert r.json()["status"] == "pending"
    async with get_sessionmaker()() as session:
        job = await session.scalar(select(CsvImportJob).where(CsvImportJob.id == job_id))
        await session.refresh(job, ["content"])
        await process_job(session, job)
        await session.commit()
    detail = (await client.get(f"/api/v1/employees/imports/{job_id}", headers=org.h)).json()
    assert detail["status"] == "completed_with_errors"
    assert (detail["total_rows"], detail["created_rows"], detail["skipped_rows"], detail["error_rows"]) == (
        7,
        2,
        1,
        4,
    )
    codes = {e["error_code"] for e in detail["errors"]}
    assert codes == {
        "DUPLICATE_IN_FILE",
        "INVALID_EMAIL",
        "DUPLICATE_EXISTING_USER",
        "REQUIRED_FIELD_MISSING",
        "DEPARTMENT_PATH_INVALID",
    }
    completed = await events("csv_import.completed")
    assert completed[0].payload["created_rows"] == 2
    departments = (await client.get("/api/v1/departments", headers=org.h)).json()["items"]
    assert {d["name"] for d in departments} == {"HQ", "Engineering"}
    assert len({d["knowledge_space_id"] for d in departments}) == 2
    admin = (await client.get("/api/v1/me", headers=org.h)).json()
    assert all(d["knowledge_space_id"] and d["responsible_user_id"] == admin["id"] for d in departments)

    missing = await client.post(
        "/api/v1/employees/imports", files={"other": ("x.csv", b"a", "text/csv")}, headers=org.h
    )
    assert missing.status_code == 422 and missing.json()["errors"][0]["code"] == "FILE_REQUIRED"


async def test_csv_import_bad_headers(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    r = await client.post(
        "/api/v1/employees/imports", files={"file": ("x.csv", b"mail,name\na,b\n", "text/csv")}, headers=org.h
    )
    async with get_sessionmaker()() as session:
        job = await session.get(CsvImportJob, r.json()["id"])
        await session.refresh(job, ["content"])
        await process_job(session, job)
        await session.commit()
    detail = (await client.get(f"/api/v1/employees/imports/{r.json()['id']}", headers=org.h)).json()
    assert detail["status"] == "failed"
    assert detail["errors"][0]["row_number"] == 0 and detail["errors"][0]["error_code"] == "FILE_INVALID"


async def test_tenant_isolation(client: AsyncTestClient[Any]) -> None:
    a = await register(client, "Alpha")
    b = await register(client, "Beta")
    dept = await a.department("Secret")
    user = await a.invite("x@example.com")
    for url in (f"/api/v1/departments/{dept['id']}", f"/api/v1/employees/{user['id']}"):
        r = await client.get(url, headers=b.h)
        assert r.status_code == 404
    lesson = await a.published_lesson()
    r = await client.get(f"/api/v1/lessons/{lesson['id']}", headers=b.h)
    assert r.status_code == 404 and r.json()["detail"] == "Lesson not found"


async def test_department_metadata_and_private_space(client: AsyncTestClient[Any]) -> None:
    import uuid

    from app.db.models import KBAccessRule, KBResponsible, KBSpace

    org = await register(client)
    other = await register(client, "Other")
    admin = (await client.get("/api/v1/me", headers=org.h)).json()
    head, hh = await org.employee("head@example.com")
    pending = await org.invite("pending@example.com")
    foreign, _ = await other.employee("foreign@example.com")
    for head_id in (pending["id"], foreign["id"], str(uuid.uuid4())):
        invalid = await client.post(
            "/api/v1/departments", headers=org.h, json={"name": "Invalid", "head_user_id": head_id}
        )
        assert invalid.status_code == 422 and invalid.json()["errors"][0]["code"] == "INVALID_HEAD"
    response = await client.post(
        "/api/v1/departments",
        headers=org.h,
        json={"name": "Research", "description": "Scope", "head_user_id": head["id"]},
    )
    assert response.status_code == 201, response.text
    dept = response.json()
    assert dept["description"] == "Scope" and dept["responsible_user_id"] == head["id"]
    space_id = dept["knowledge_space_id"]
    assert space_id
    async with get_sessionmaker()() as session:
        space = await session.get(KBSpace, uuid.UUID(space_id))
        assert str(space.department_id) == dept["id"] and str(space.organization_id) == org.id
        assert not await session.scalar(select(KBAccessRule.id).where(KBAccessRule.space_id == space.id))
        assert not await session.scalar(select(KBResponsible.id).where(KBResponsible.space_id == space.id))
    for headers in (hh, other.h):
        assert (await client.get(f"/api/v1/kb/spaces/{space_id}", headers=headers)).status_code == 404
        assert space_id not in {
            s["id"] for s in (await client.get("/api/v1/kb/spaces", headers=headers)).json()
        }
    regular = await client.post("/api/v1/kb/spaces", headers=org.h, json={"name": "Regular"})
    assert regular.status_code == 201
    listed = (await client.get("/api/v1/kb/spaces", headers=org.h)).json()
    assert {space_id, regular.json()["id"]} <= {s["id"] for s in listed}
    url = f"/api/v1/departments/{dept['id']}"
    invalid = await client.patch(
        url, headers=org.h, json={"description": "wrong", "head_user_id": foreign["id"]}
    )
    assert invalid.status_code == 422
    unchanged = (await client.get(url, headers=org.h)).json()
    assert unchanged["description"] == "Scope" and unchanged["head_user_id"] == head["id"]
    patched = (await client.patch(url, headers=org.h, json={"name": "Renamed"})).json()
    assert patched["description"] == "Scope" and patched["head_user_id"] == head["id"]
    cleared = (
        await client.patch(url, headers=org.h, json={"description": None, "head_user_id": None})
    ).json()
    assert cleared["description"] is None and cleared["responsible_user_id"] == admin["id"]
    assert cleared["knowledge_space_id"] == space_id
    assert (await client.patch(url, headers=org.h, json={"description": "x" * 5001})).status_code == 422
    assert (await client.patch(url, headers=other.h, json={"description": "cross-tenant"})).status_code == 404
    await client.patch(url, headers=org.h, json={"head_user_id": head["id"]})
    assert (
        await client.patch(f"/api/v1/employees/{head['id']}", headers=org.h, json={"status": "blocked"})
    ).status_code == 200
    blocked = (await client.get(url, headers=org.h)).json()
    assert blocked["head_user_id"] == head["id"] and blocked["responsible_user_id"] == admin["id"]
    assert (await client.delete(f"/api/v1/employees/{head['id']}", headers=org.h)).status_code == 204
    deleted = (await client.get(url, headers=org.h)).json()
    assert deleted["head_user_id"] is None and deleted["responsible_user_id"] == admin["id"]


async def test_department_backfill_is_idempotent(client: AsyncTestClient[Any]) -> None:
    import importlib.util
    from pathlib import Path

    from sqlalchemy import delete, func

    from app.db.models import Department, KBSpace

    org = await register(client)
    dept = await org.department("Legacy")
    spec = importlib.util.spec_from_file_location(
        "department_migration", Path("migrations/versions/20261206_0021_department_metadata.py")
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    async with get_sessionmaker()() as session:
        await session.execute(delete(KBSpace).where(KBSpace.department_id == dept["id"]))
        connection = await session.connection()
        await connection.run_sync(migration.backfill)
        first = await session.scalar(select(KBSpace.id).where(KBSpace.department_id == dept["id"]))
        await connection.run_sync(migration.backfill)
        assert await session.scalar(select(KBSpace.id).where(KBSpace.department_id == dept["id"])) == first
        assert await session.scalar(select(func.count()).select_from(KBSpace)) == 1
        # With no active admin, unresolved responsibility is explicit rather than cross-tenant.
        from app.db.base import UserStatus
        from app.db.models import User
        from app.domains.departments.service import compute_counters

        admin = await session.scalar(select(User).where(User.organization_id == org.id))
        admin.status = UserStatus.blocked
        await session.flush()
        counters = await compute_counters(session, admin.organization_id)
        department = await session.scalar(select(Department).where(Department.id == dept["id"]))
        assert counters[department.id].responsible_user_id is None
        await session.commit()
