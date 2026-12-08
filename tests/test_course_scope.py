from typing import Any

from litestar.testing import AsyncTestClient

from tests.conftest import register


async def test_workspace_reader_cannot_open_an_unlisted_course(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    workspace = (await client.post("/api/v1/workspaces", json={"name": "Partner"}, headers=org.h)).json()
    visible = (
        await client.post(
            "/api/v1/courses", json={"title": "Shared", "workspace_id": workspace["id"]}, headers=org.h
        )
    ).json()
    hidden = (await client.post("/api/v1/courses", json={"title": "Private"}, headers=org.h)).json()
    reader, headers = await org.employee("reader@example.com")
    granted = await client.post(
        f"/api/v1/employees/{reader['id']}/roles",
        json={"role_code": "observer", "workspace_id": workspace["id"]},
        headers=org.h,
    )
    assert granted.status_code == 201, granted.text
    listed = (await client.get("/api/v1/courses", headers=headers)).json()
    assert [course["id"] for course in listed["items"]] == [visible["id"]]
    assert (await client.get(f"/api/v1/courses/{visible['id']}", headers=headers)).status_code == 200
    assert (await client.get(f"/api/v1/courses/{hidden['id']}", headers=headers)).status_code == 404
