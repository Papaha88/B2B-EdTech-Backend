"""Offline lesson packages: manifest, package content without answer keys, resources, ETag, access."""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from litestar.testing import AsyncTestClient
from sqlalchemy import update

from app.db.base import AssignmentStatus
from app.db.models import Assignment
from app.db.session import get_sessionmaker
from app.domains.lessons.blocks import video_provider
from tests.conftest import Org, register
from tests.test_ai_assistant import assign

API = "/api/v1"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
QUESTION = {
    "type": "question_single",
    "payload": {
        "prompt": "Which?",
        "options": {"a": "SECRET-RIGHT", "b": "wrong"},
        "correct_option_key": "a",
    },
}
MULTI = {
    "type": "question_multiple",
    "payload": {
        "prompt": "Pick",
        "options": {"a": "x", "b": "y", "c": "z"},
        "correct_option_keys": ["a", "c"],
    },
}
MATCH = {
    "type": "question_matching",
    "payload": {
        "prompt": "Match",
        "left_items": [{"key": "l1", "label": "A"}, {"key": "l2", "label": "B"}],
        "right_items": [{"key": "r1", "label": "1"}, {"key": "r2", "label": "2"}],
        "correct_pairs": {"l1": "r2", "l2": "r1"},
    },
}
TEXT = {"type": "text", "payload": {"content": "<p>Intro</p>"}}


async def lesson_with_image(client: AsyncTestClient[Any], org: Org, title: str = "Images") -> dict[str, Any]:
    r = await client.post(f"{API}/lessons", json={"title": title}, headers=org.h)
    lesson = r.json()
    up = await client.post(
        f"{API}/lessons/{lesson['id']}/images", files={"file": ("a.png", PNG, "image/png")}, headers=org.h
    )
    assert up.status_code == 201, up.text
    for block in (
        {"type": "image", "payload": {"asset_id": up.json()["id"], "alt": "scheme"}},
        {"type": "video_link", "payload": {"url": "https://youtu.be/abc"}},
        TEXT,
    ):
        assert (
            await client.post(f"{API}/lessons/{lesson['id']}/blocks", json=block, headers=org.h)
        ).status_code == 201
    assert (await client.post(f"{API}/lessons/{lesson['id']}/publish", headers=org.h)).status_code == 200
    return lesson


async def set_assignment(assignment_id: str, **values: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(Assignment).where(Assignment.id == uuid.UUID(assignment_id)).values(**values)
        )


def test_video_provider_detection() -> None:
    assert video_provider("https://youtu.be/x") == "youtube"
    assert video_provider("https://player.vimeo.com/video/1") == "vimeo"
    assert video_provider("https://rutube.ru/video/1") == "rutube"
    assert video_provider("https://example.com/v.mp4") is None


async def test_package_has_blocks_without_answer_keys(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, eh = await org.employee("emp@example.com")
    lesson = await org.published_lesson([TEXT, QUESTION, MULTI, MATCH], title="Safety")
    a = await assign(client, org, lesson["id"], emp["id"], is_required=True)

    r = await client.get(f"{API}/offline/lessons/{a['id']}", headers=eh)
    assert r.status_code == 200, r.text
    package = r.json()
    assert [b["type"] for b in package["blocks"]] == [
        "text",
        "question_single",
        "question_multiple",
        "question_matching",
    ]
    assert "correct_" not in json.dumps(package)
    assert package["blocks"][1]["payload"]["options"] == {"a": "SECRET-RIGHT", "b": "wrong"}
    assert package["resources"] == [] and package["limitations"] == []
    assert package["lesson"]["title"] == "Safety" and package["assignment"]["is_required"] is True
    assert package["version"]["id"] == lesson["current_version_id"]


async def test_images_are_resources_and_external_video_a_placeholder(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, eh = await org.employee("emp@example.com")
    lesson = await lesson_with_image(client, org)
    a = await assign(client, org, lesson["id"], emp["id"])

    package = (await client.get(f"{API}/offline/lessons/{a['id']}", headers=eh)).json()
    image, video = package["resources"]
    assert image["kind"] == "image" and image["offline_available"] is True
    assert image["mime_type"] == "image/png" and image["size_bytes"] == len(PNG)
    assert image["checksum_sha256"] == hashlib.sha256(PNG).hexdigest()
    assert image["block_id"] == package["blocks"][0]["id"]
    assert (
        video["kind"] == "external_video"
        and video["provider"] == "youtube"
        and video["offline_available"] is False
    )
    assert package["limitations"] == ["external_video"]
    assert package["resources_bytes"] == len(PNG)
    assert package["total_bytes"] == package["json_bytes"] + len(PNG)
    downloaded = await client.get(image["url"], headers=eh)
    assert downloaded.status_code == 200 and downloaded.content == PNG


async def test_manifest_lists_only_own_open_assignments_in_deadline_order(
    client: AsyncTestClient[Any],
) -> None:
    org = await register(client)
    emp, eh = await org.employee("emp@example.com")
    other, oh = await org.employee("other@example.com")
    now = datetime.now(UTC)
    ids: dict[str, str] = {}
    for title, due in (("late", now + timedelta(days=5)), ("soon", now + timedelta(days=1)), ("none", None)):
        lesson = await org.published_lesson([TEXT], title=title)
        a = await assign(client, org, lesson["id"], emp["id"], **({"due_at": due.isoformat()} if due else {}))
        ids[title] = a["id"]
    done = await org.published_lesson([TEXT], title="done")
    revoked = await org.published_lesson([TEXT], title="revoked")
    a_done = await assign(client, org, done["id"], emp["id"])
    a_revoked = await assign(client, org, revoked["id"], emp["id"])
    await set_assignment(a_done["id"], status=AssignmentStatus.completed)
    await set_assignment(a_revoked["id"], status=AssignmentStatus.revoked)
    await set_assignment(ids["late"], status=AssignmentStatus.in_progress)

    page = (await client.get(f"{API}/offline/lessons", params={"limit": 2}, headers=eh)).json()
    assert page["total"] == 3 and [i["title"] for i in page["items"]] == ["soon", "late"]
    rest = (await client.get(f"{API}/offline/lessons", params={"limit": 2, "offset": 2}, headers=eh)).json()
    assert [i["title"] for i in rest["items"]] == ["none"]
    item = page["items"][0]
    assert item["package_url"] == f"/api/v1/offline/lessons/{ids['soon']}"
    assert "blocks" not in item and item["blocks_count"] == 1

    assert (await client.get(f"{API}/offline/lessons", headers=oh)).json()["total"] == 0
    assert (await client.get(f"{API}/offline/lessons/{ids['soon']}", headers=oh)).status_code == 404
    assert (await client.get(f"{API}/offline/lessons/{a_done['id']}", headers=eh)).status_code == 404
    outsider = await register(client, "Other Corp")
    assert (await client.get(f"{API}/offline/lessons/{ids['soon']}", headers=outsider.h)).status_code == 404


async def test_etag_tracks_content_not_assignment_state(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, eh = await org.employee("emp@example.com")
    lesson = await org.published_lesson([TEXT, QUESTION])
    a = await assign(client, org, lesson["id"], emp["id"])
    url = f"{API}/offline/lessons/{a['id']}"

    assert (await client.get(url)).status_code == 401
    first = await client.get(url, headers=eh)
    etag = first.headers["etag"]
    assert etag == f'"{first.json()["package_version"]}"'
    assert first.headers["cache-control"] == "private, no-cache"
    assert (await client.get(url, headers={**eh, "If-None-Match": etag})).status_code == 304

    await set_assignment(a["id"], status=AssignmentStatus.in_progress)
    second = await client.get(url, headers=eh)
    assert second.headers["etag"] == etag and second.json()["assignment"]["status"] == "in_progress"
