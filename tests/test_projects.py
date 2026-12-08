from typing import Any

from litestar.testing import AsyncTestClient

from tests.conftest import register


async def test_project_members_access_and_management_are_separate(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    manager, mh = await org.employee("pm@example.com")
    reader, rh = await org.employee("reader@example.com")
    outsider, oh = await org.employee("outside@example.com")
    response = await client.post(
        "/api/v1/projects",
        headers=org.h,
        json={"name": "Product", "description": "Project KB", "manager_id": manager["id"]},
    )
    assert response.status_code == 201, response.text
    project = response.json()
    pid, sid = project["id"], project["knowledge_space_id"]
    assert project["responsible_user_id"] == manager["id"]
    assert (await client.get(f"/api/v1/projects/{pid}", headers=oh)).status_code == 404
    manager_view = await client.get(f"/api/v1/kb/spaces/{sid}", headers=mh)
    assert manager_view.status_code == 200, manager_view.text
    assert set(manager_view.json()["capabilities"]) >= {"read", "write", "approve"}
    assert (await client.get(f"/api/v1/kb/spaces/{sid}", headers=oh)).status_code == 404
    added = await client.put(f"/api/v1/projects/{pid}/members/{reader['id']}", headers=mh, json={})
    assert added.status_code == 200, added.text
    assert added.json()["access_level"] == "reader"
    assert (await client.get(f"/api/v1/kb/spaces/{sid}", headers=rh)).status_code == 200
    denied = await client.post(f"/api/v1/kb/spaces/{sid}/documents", headers=rh, json={"title": "Denied"})
    assert denied.status_code == 403
    assert (
        await client.put(
            f"/api/v1/projects/{pid}/members/{reader['id']}", headers=mh, json={"access_level": "editor"}
        )
    ).status_code == 200
    created = await client.post(f"/api/v1/kb/spaces/{sid}/documents", headers=rh, json={"title": "Allowed"})
    assert created.status_code == 201, created.text
    assert created.json()["capabilities"] == ["read", "write"]
    assert (
        await client.patch(f"/api/v1/projects/{pid}", headers=mh, json={"manager_id": outsider["id"]})
    ).status_code == 403
    assert (await client.delete(f"/api/v1/projects/{pid}", headers=mh)).status_code == 403
    assert (
        await client.delete(f"/api/v1/projects/{pid}/members/{reader['id']}", headers=mh)
    ).status_code == 204
    assert (await client.get(f"/api/v1/kb/spaces/{sid}", headers=rh)).status_code == 404


async def test_project_cap_tasks_and_department_assignees(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    department = await org.department("Backend")
    employee, eh = await org.employee("dev@example.com", department_id=department["id"])
    other, oh = await org.employee("other@example.com")
    await client.patch(
        "/api/v1/organization/membership-limits", headers=org.h, json={"max_projects_per_employee": 1}
    )
    projects = []
    for name in ("One", "Two"):
        response = await client.post("/api/v1/projects", headers=org.h, json={"name": name})
        assert response.status_code == 201, response.text
        projects.append(response.json())
    pid = projects[0]["id"]
    assert (
        await client.put(f"/api/v1/projects/{pid}/members/{employee['id']}", headers=org.h, json={})
    ).status_code == 200
    rejected = await client.put(
        f"/api/v1/projects/{projects[1]['id']}/members/{employee['id']}", headers=org.h, json={}
    )
    assert rejected.status_code == 409
    await client.put(f"/api/v1/projects/{pid}/members/{other['id']}", headers=org.h, json={})
    task = await client.post(
        f"/api/v1/projects/{pid}/tasks",
        headers=org.h,
        json={
            "title": "Shared",
            "department_ids": [department["id"]],
            "employee_ids": [employee["id"]],
        },
    )
    assert task.status_code == 201, task.text
    assert task.json()["assignee_ids"] == [employee["id"]]
    tid = task.json()["id"]
    assert (
        await client.patch(f"/api/v1/projects/{pid}/tasks/{tid}", headers=eh, json={"status": "in_review"})
    ).status_code == 200
    assert (
        await client.patch(f"/api/v1/projects/{pid}/tasks/{tid}", headers=oh, json={"status": "done"})
    ).status_code == 403
    assert (
        await client.patch(f"/api/v1/projects/{pid}/tasks/{tid}", headers=eh, json={"title": "Escalation"})
    ).status_code == 403
    assert (await client.get(f"/api/v1/projects/{pid}/tasks", headers=oh)).json()[0]["status"] == "in_review"


async def test_project_learning_and_tenant_isolation(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    foreign = await register(client, name="Foreign")
    employee, eh = await org.employee("learner@example.com")
    response = await client.post("/api/v1/projects", headers=org.h, json={"name": "Learning"})
    assert response.status_code == 201, response.text
    pid = response.json()["id"]
    await client.put(f"/api/v1/projects/{pid}/members/{employee['id']}", headers=org.h, json={})
    lesson = await org.published_lesson()
    assigned = await client.post(
        f"/api/v1/projects/{pid}/learning", headers=org.h, json={"lesson_id": lesson["id"]}
    )
    assert assigned.status_code == 201, assigned.text
    assert [row["employee_id"] for row in assigned.json()] == [employee["id"]]
    scoped_assignments = await client.get(f"/api/v1/assignments?project_id={pid}", headers=eh)
    assert scoped_assignments.status_code == 200
    assert [item["employee_id"] for item in scoped_assignments.json()["items"]] == [employee["id"]]
    assert (await client.get(f"/api/v1/projects/{pid}/learning", headers=eh)).json()[0][
        "lesson_id"
    ] == lesson["id"]
    assert (await client.get(f"/api/v1/projects/{pid}/tasks", headers=foreign.h)).status_code == 404
    assert (await client.get(f"/api/v1/employees/{employee['id']}/projects", headers=org.h)).json()[0][
        "id"
    ] == pid


async def test_task_can_be_created_and_updated_without_assignees(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    employee, eh = await org.employee("task-owner@example.com")
    project = await client.post("/api/v1/projects", headers=org.h, json={"name": "Backlog"})
    assert project.status_code == 201, project.text
    pid = project.json()["id"]
    tasks_url = f"/api/v1/projects/{pid}/tasks"

    created = await client.post(tasks_url, headers=org.h, json={"title": "Plan the release"})
    assert created.status_code == 201, created.text
    assert created.json()["assignee_ids"] == []
    task_url = f"{tasks_url}/{created.json()['id']}"

    member_url = f"/api/v1/projects/{pid}/members/{employee['id']}"
    assert (await client.put(member_url, headers=org.h, json={})).status_code == 200
    assigned = await client.patch(task_url, headers=org.h, json={"employee_ids": [employee["id"]]})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignee_ids"] == [employee["id"]]

    cleared = await client.patch(task_url, headers=org.h, json={"employee_ids": [], "department_ids": []})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["assignee_ids"] == []
    assert (await client.get(tasks_url, headers=org.h)).json()[0]["assignee_ids"] == []
    assert (await client.patch(task_url, headers=eh, json={"status": "done"})).status_code == 403
