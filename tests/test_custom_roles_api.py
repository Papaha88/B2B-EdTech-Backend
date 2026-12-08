"""Tenant and boundary checks for custom role APIs and KB enforcement."""

from typing import Any

from litestar.testing import AsyncTestClient

from tests.conftest import register


async def test_custom_role_grants_are_tenant_bound_and_apply_to_kb(
    client: AsyncTestClient[Any],
) -> None:
    owner = await register(client, name="Role owner")
    foreign = await register(client, name="Foreign role org")
    employee, employee_headers = await owner.employee("reader@example.com")
    role = await client.post(
        "/api/v1/access/roles",
        headers=owner.h,
        json={"name": "KB writer", "permissions": ["kb.write"]},
    )
    assert role.status_code == 201, role.text

    space = await client.post(
        "/api/v1/kb/spaces",
        headers=owner.h,
        json={"name": "Private department KB", "visibility": "restricted"},
    )
    assert space.status_code == 201, space.text
    space_id = space.json()["id"]
    document = await client.post(
        f"/api/v1/kb/spaces/{space_id}/documents", headers=owner.h, json={"title": "Policy"}
    )
    assert document.status_code == 201, document.text
    document_id = document.json()["id"]

    binding = await client.post(
        "/api/v1/access/bindings",
        headers=owner.h,
        json={
            "role_id": role.json()["id"],
            "subject_type": "user",
            "subject_id": employee["id"],
            "boundary": "kb_space",
            "boundary_id": space_id,
        },
    )
    assert binding.status_code == 201, binding.text

    readable = await client.get(f"/api/v1/kb/documents/{document_id}", headers=employee_headers)
    assert readable.status_code == 200, readable.text
    assert readable.json()["capabilities"] == ["read", "write"]
    assert (
        await client.patch(
            f"/api/v1/kb/documents/{document_id}",
            headers=employee_headers,
            json={"title": "Renamed"},
        )
    ).status_code == 200
    assert (
        await client.get(f"/api/v1/kb/documents/{document_id}/access", headers=employee_headers)
    ).status_code == 403

    foreign_binding = await client.post(
        "/api/v1/access/bindings",
        headers=foreign.h,
        json={
            "role_id": role.json()["id"],
            "subject_type": "user",
            "subject_id": employee["id"],
            "boundary": "organization",
            "boundary_id": None,
        },
    )
    assert foreign_binding.status_code == 404

    changed_role = await client.patch(
        f"/api/v1/access/roles/{role.json()['id']}",
        headers=owner.h,
        json={"name": "KB writer", "permissions": ["kb.read"]},
    )
    assert changed_role.status_code == 200, changed_role.text
    assert (
        await client.patch(
            f"/api/v1/kb/documents/{document_id}",
            headers=employee_headers,
            json={"title": "No longer editable"},
        )
    ).status_code == 403

    revoked = await client.delete(f"/api/v1/access/bindings/{binding.json()['id']}", headers=owner.h)
    assert revoked.status_code == 204
    assert (
        await client.get(f"/api/v1/kb/documents/{document_id}", headers=employee_headers)
    ).status_code == 404


async def test_custom_role_mutations_are_admin_only(client: AsyncTestClient[Any]) -> None:
    org = await register(client, name="Role admin boundary")
    _, employee_headers = await org.employee("not-admin@example.com")
    response = await client.post(
        "/api/v1/access/roles",
        headers=employee_headers,
        json={"name": "Escalation", "permissions": ["kb.manage"]},
    )
    assert response.status_code == 403


async def test_inherited_role_revocation_preserves_independent_direct_grant(
    client: AsyncTestClient[Any],
) -> None:
    org = await register(client)
    department = await org.department("Engineering")
    employee, headers = await org.employee("inherited@example.com", department_id=department["id"])
    space_id = department["knowledge_space_id"]
    role = await client.post(
        "/api/v1/access/roles",
        headers=org.h,
        json={"name": "Department writer", "permissions": ["kb.write"]},
    )
    assert role.status_code == 201
    role_id = role.json()["id"]
    for subject_type, subject_id in (("department", department["id"]), ("user", employee["id"])):
        binding = await client.post(
            "/api/v1/access/bindings",
            headers=org.h,
            json={
                "role_id": role_id,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "boundary": "department",
                "boundary_id": department["id"],
            },
        )
        assert binding.status_code == 201, binding.text
    effective = (await client.get("/api/v1/access/effective", headers=headers)).json()
    assert {grant["subject_type"] for grant in effective["grants"]} == {"department", "user"}
    visible = await client.get(f"/api/v1/kb/spaces/{space_id}", headers=headers)
    assert visible.status_code == 200
    assert visible.json()["capabilities"] == ["read", "write"]

    removed = await client.delete(
        f"/api/v1/departments/{department['id']}/members/{employee['id']}", headers=org.h
    )
    assert removed.status_code == 200
    effective = (await client.get("/api/v1/access/effective", headers=headers)).json()
    assert [grant["subject_type"] for grant in effective["grants"]] == ["user"]
    assert (await client.get(f"/api/v1/kb/spaces/{space_id}", headers=headers)).status_code == 200

    deleted = await client.delete(f"/api/v1/access/roles/{role_id}", headers=org.h)
    assert deleted.status_code == 204
    assert (await client.get(f"/api/v1/kb/spaces/{space_id}", headers=headers)).status_code == 404
