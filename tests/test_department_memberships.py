from typing import Any

from litestar.testing import AsyncTestClient

from tests.conftest import register


async def test_employee_has_multiple_direct_departments_and_legacy_primary(
    client: AsyncTestClient[Any],
) -> None:
    org = await register(client)
    primary = await org.department("Primary")
    secondary = await org.department("Secondary")
    employee, _ = await org.employee("member@example.com", department_id=primary["id"])

    added = await client.post(
        f"/api/v1/departments/{secondary['id']}/members/{employee['id']}", headers=org.h
    )
    assert added.status_code == 201, added.text
    result = added.json()
    assert result["department_ids"] == sorted([primary["id"], secondary["id"]])
    assert {d["id"] for d in result["departments"]} == {primary["id"], secondary["id"]}

    detail = (await client.get(f"/api/v1/employees/{employee['id']}", headers=org.h)).json()
    assert detail["department_id"] == primary["id"]
    assert set(detail["department_ids"]) == {primary["id"], secondary["id"]}
    assert {d["id"] for d in detail["departments"]} == {primary["id"], secondary["id"]}

    removed_primary = await client.delete(
        f"/api/v1/departments/{primary['id']}/members/{employee['id']}", headers=org.h
    )
    assert removed_primary.status_code == 200, removed_primary.text
    after = (await client.get(f"/api/v1/employees/{employee['id']}", headers=org.h)).json()
    assert after["department_id"] is None
    assert after["department_ids"] == [secondary["id"]]


async def test_membership_cap_and_settings(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    first = await org.department("First")
    second = await org.department("Second")
    third = await org.department("Third")
    employee, _ = await org.employee("capped@example.com", department_id=first["id"])

    settings_url = "/api/v1/organization/membership-limits"
    current = await client.get(settings_url, headers=org.h)
    assert current.status_code == 200
    assert current.json() == {
        "max_departments_per_employee": None,
        "max_projects_per_employee": None,
    }
    updated = await client.patch(
        settings_url,
        json={"max_departments_per_employee": 2, "max_projects_per_employee": 5},
        headers=org.h,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json() == {
        "max_departments_per_employee": 2,
        "max_projects_per_employee": 5,
    }

    assert (
        await client.post(
            f"/api/v1/departments/{second['id']}/members/{employee['id']}", headers=org.h
        )
    ).status_code == 201
    rejected = await client.post(
        f"/api/v1/departments/{third['id']}/members/{employee['id']}", headers=org.h
    )
    assert rejected.status_code == 409 and rejected.json()["code"] == "MEMBERSHIP_LIMIT_REACHED"

    invalid = await client.patch(settings_url, json={"max_projects_per_employee": 0}, headers=org.h)
    assert invalid.status_code == 422 and invalid.json()["errors"][0]["code"] == "INVALID_MEMBERSHIP_LIMIT"


async def test_membership_tenant_and_active_department_isolation(
    client: AsyncTestClient[Any],
) -> None:
    owner = await register(client, name="Owner")
    other = await register(client, name="Other")
    dept = await owner.department("Owner department")
    foreign, _ = await other.employee("foreign@example.com")

    cross_tenant = await client.post(
        f"/api/v1/departments/{dept['id']}/members/{foreign['id']}", headers=owner.h
    )
    assert cross_tenant.status_code == 404

    archived = await owner.department("Archived")
    await client.post(f"/api/v1/departments/{archived['id']}/archive", headers=owner.h)
    local, _ = await owner.employee("local@example.com")
    response = await client.post(
        f"/api/v1/departments/{archived['id']}/members/{local['id']}", headers=owner.h
    )
    assert response.status_code == 409 and response.json()["code"] == "DEPARTMENT_ARCHIVED"


async def test_membership_changes_require_admin_or_department_head(
    client: AsyncTestClient[Any],
) -> None:
    org = await register(client)
    head, head_headers = await org.employee("head@example.com")
    member, _ = await org.employee("member@example.com")
    dept_response = await client.post(
        "/api/v1/departments",
        json={"name": "Managed", "head_user_id": head["id"]},
        headers=org.h,
    )
    assert dept_response.status_code == 201
    department_id = dept_response.json()["id"]

    added_by_head = await client.post(
        f"/api/v1/departments/{department_id}/members/{member['id']}", headers=head_headers
    )
    assert added_by_head.status_code == 201, added_by_head.text
    directory = await client.get("/api/v1/departments/tree", headers=head_headers)
    assert directory.status_code == 200, directory.text
    assert [node["department"]["id"] for node in directory.json()] == [department_id]
    me = await client.get("/api/v1/me", headers=head_headers)
    assert me.status_code == 200
    assert [department["id"] for department in me.json()["headed_departments"]] == [department_id]
    scoped_employees = await client.get(
        f"/api/v1/employees?department_id={department_id}", headers=head_headers
    )
    assert scoped_employees.status_code == 200
    assert {row["id"] for row in scoped_employees.json()["items"]} == {member["id"]}
    employee_detail = await client.get(f"/api/v1/employees/{member['id']}", headers=head_headers)
    assert employee_detail.status_code == 200
    assert employee_detail.json()["departments"][0]["head_user_id"] == head["id"]
    outsider, outsider_headers = await org.employee("outsider@example.com")
    denied = await client.post(
        f"/api/v1/departments/{department_id}/members/{outsider['id']}", headers=outsider_headers
    )
    assert denied.status_code == 403
    assert (
        await client.post(
            f"/api/v1/departments/{department_id}/members/{member['id']}", headers=org.h
        )
    ).status_code == 201
