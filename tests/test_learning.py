from typing import Any

from litestar.testing import AsyncTestClient
from sqlalchemy import select

from app.core.events import envelope
from app.db.models import Notification
from app.db.session import get_sessionmaker
from app.domains.notifications.rules import handle_event
from tests.conftest import events, register

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def test_lesson_authoring_and_versions(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    r = await client.post(
        "/api/v1/lessons", json={"title": "Fire safety", "tags": [" Safety ", "safety", "HR"]}, headers=org.h
    )
    assert r.status_code == 201
    lesson = r.json()
    assert lesson["status"] == "draft" and lesson["tags"] == ["safety", "hr"]
    lid = lesson["id"]

    invalid = [
        ({"type": "nope", "payload": {}}, "UNSUPPORTED_BLOCK_TYPE"),
        ({"type": "video_link", "payload": {"url": "http://youtube.com/x"}}, "UNSAFE_URL"),
        ({"type": "video_link", "payload": {"url": "https://evil.com/x"}}, "PROVIDER_NOT_ALLOWED"),
        ({"type": "image", "payload": {"asset_id": "not-a-uuid"}}, "INVALID_ASSET_ID"),
        (
            {
                "type": "question_single",
                "payload": {"prompt": "p", "options": {"a": "1"}, "correct_option_key": "a"},
            },
            "INVALID_OPTIONS",
        ),
        (
            {
                "type": "question_single",
                "payload": {"prompt": "p", "options": {"a": "1", "b": "2"}, "correct_option_key": "z"},
            },
            "INVALID_CORRECT_KEY",
        ),
        (
            {
                "type": "question_multiple",
                "payload": {"prompt": "p", "options": {"a": "1", "b": "2"}, "correct_option_keys": []},
            },
            "INVALID_CORRECT_KEYS",
        ),
        (
            {
                "type": "question_matching",
                "payload": {
                    "prompt": "p",
                    "left_items": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}],
                    "right_items": [{"key": "x", "label": "X"}, {"key": "y", "label": "Y"}],
                    "correct_pairs": {"a": "x", "b": "x"},
                },
            },
            "INVALID_CORRECT_PAIRS",
        ),
    ]
    for block, code in invalid:
        resp = await client.post(f"/api/v1/lessons/{lid}/blocks", json=block, headers=org.h)
        assert resp.status_code == 422, (code, resp.text)
        assert resp.json()["errors"][0]["code"] == code

    empty_publish = await client.post(f"/api/v1/lessons/{lid}/publish", headers=org.h)
    assert empty_publish.status_code == 422 and empty_publish.json()["errors"][0]["code"] == "EMPTY_LESSON"

    upload = await client.post(
        f"/api/v1/lessons/{lid}/images", files={"file": ("a.png", PNG, "image/png")}, headers=org.h
    )
    assert upload.status_code == 201, upload.text
    asset = upload.json()
    bad_upload = await client.post(
        f"/api/v1/lessons/{lid}/images", files={"file": ("a.png", b"GIF00", "image/png")}, headers=org.h
    )
    assert bad_upload.json()["errors"][0]["code"] == "UNSUPPORTED_IMAGE_FORMAT"

    text = await client.post(
        f"/api/v1/lessons/{lid}/blocks",
        json={
            "type": "text",
            "payload": {"content": "<p onclick='x()'>Hi<script>bad()</script></p>", "extra": 1},
        },
        headers=org.h,
    )
    assert text.status_code == 201
    assert text.json()["payload"] == {"content": "<p>Hi</p>"}
    img = await client.post(
        f"/api/v1/lessons/{lid}/blocks",
        json={"type": "image", "payload": {"asset_id": asset["id"], "alt": "pic"}},
        headers=org.h,
    )
    q = await client.post(
        f"/api/v1/lessons/{lid}/blocks",
        json={
            "type": "question_multiple",
            "payload": {"prompt": "p", "options": {"a": "1", "b": "2"}, "correct_option_keys": ["b", "a"]},
        },
        headers=org.h,
    )
    assert q.json()["payload"]["correct_option_keys"] == ["a", "b"]
    assert q.json()["payload"]["scoring_policy"] == "exact_set_v1"

    # optimistic lock on block order: 1 (create) + 3 blocks = revision 4
    ids = [q.json()["id"], text.json()["id"], img.json()["id"]]
    stale = await client.patch(
        f"/api/v1/lessons/{lid}/blocks/order", json={"block_ids": ids, "expected_version": 1}, headers=org.h
    )
    assert stale.status_code == 409
    partial = await client.patch(
        f"/api/v1/lessons/{lid}/blocks/order",
        json={"block_ids": ids[:2], "expected_version": 4},
        headers=org.h,
    )
    assert partial.json()["errors"][0]["code"] == "INVALID_BLOCK_ORDER"
    ordered = await client.patch(
        f"/api/v1/lessons/{lid}/blocks/order", json={"block_ids": ids, "expected_version": 4}, headers=org.h
    )
    assert ordered.status_code == 200
    assert [b["id"] for b in ordered.json()["blocks"]] == ids and ordered.json()["version"] == 5

    published = await client.post(f"/api/v1/lessons/{lid}/publish", headers=org.h)
    assert published.status_code == 200
    v1 = published.json()
    assert v1["version_number"] == 1 and v1["status"] == "published"
    again = await client.post(f"/api/v1/lessons/{lid}/publish", headers=org.h)
    assert again.json()["id"] == v1["id"]  # idempotent

    # editing a published lesson creates draft v2 (copy of blocks)
    patched = await client.patch(f"/api/v1/lessons/{lid}", json={"title": "Fire safety 2"}, headers=org.h)
    assert patched.json()["title"] == "Fire safety 2"
    versions = (await client.get(f"/api/v1/lessons/{lid}/versions", headers=org.h)).json()
    assert [(v["version_number"], v["status"]) for v in versions] == [(1, "published"), (2, "draft")]
    v2 = (await client.get(f"/api/v1/lessons/{lid}/versions/2", headers=org.h)).json()
    assert len(v2["blocks"]) == 3 and v2["title"] == "Fire safety 2"
    assert "correct_option_keys" in v2["blocks"][0]["payload"]  # admin sees keys

    # published block ids are not part of the draft; draft copies have their own ids
    assert (await client.delete(f"/api/v1/lessons/{lid}/blocks/{ids[1]}", headers=org.h)).status_code == 404
    draft_block = v2["blocks"][1]["id"]
    assert (
        await client.delete(f"/api/v1/lessons/{lid}/blocks/{draft_block}", headers=org.h)
    ).status_code == 204
    v2 = (await client.get(f"/api/v1/lessons/{lid}/versions/2", headers=org.h)).json()
    assert len(v2["blocks"]) == 2
    v1_detail = (await client.get(f"/api/v1/lessons/{lid}/versions/1", headers=org.h)).json()
    assert len(v1_detail["blocks"]) == 3  # published version is immutable

    republished = (await client.post(f"/api/v1/lessons/{lid}/publish", headers=org.h)).json()
    assert republished["version_number"] == 2
    versions = (await client.get(f"/api/v1/lessons/{lid}/versions", headers=org.h)).json()
    assert [v["status"] for v in versions] == ["archived", "published"]

    image = await client.get(f"/api/v1/lessons/images/{asset['id']}", headers=org.h)
    assert image.status_code == 200 and image.content == PNG
    assert image.headers["etag"] == f'"{asset["checksum"]}"'
    cached = await client.get(
        f"/api/v1/lessons/images/{asset['id']}", headers={**org.h, "If-None-Match": image.headers["etag"]}
    )
    assert cached.status_code == 304

    assert {e.event_type for e in await events()} >= {
        "lesson.created",
        "lesson.updated",
        "lesson.published",
        "lesson.image_uploaded",
        "lesson.block_order_changed",
    }


async def test_full_learning_flow(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    lesson = await org.published_lesson(retry_on_incorrect=True)
    lid = lesson["id"]
    emp, eh = await org.employee("learner@example.com", department_id=sales["id"])
    other, oh = await org.employee("other@example.com")

    # employee sees nothing until assigned
    assert (await client.get(f"/api/v1/lessons/{lid}", headers=eh)).status_code == 404
    assert (await client.get("/api/v1/lessons", headers=eh)).json()["total"] == 0

    no_dept = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": lid, "department_ids": [sales["id"]], "employee_ids": [emp["id"]]},
        headers=org.h,
    )
    assert no_dept.status_code == 422
    created = await client.post(
        "/api/v1/assignments",
        json={
            "lesson_id": lid,
            "department_ids": [sales["id"]],
            "is_required": True,
            "due_at": "2030-01-01T00:00:00+00:00",
        },
        headers=org.h,
    )
    assert created.status_code == 201, created.text
    assignments = created.json()
    assert len(assignments) == 1 and assignments[0]["employee_id"] == emp["id"]
    again = await client.post(
        "/api/v1/assignments", json={"lesson_id": lid, "department_ids": [sales["id"]]}, headers=org.h
    )
    assert again.json() == []  # idempotent
    naive = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": lid, "employee_ids": [emp["id"]], "due_at": "2030-01-01T00:00:00"},
        headers=org.h,
    )
    assert naive.status_code == 422
    aid = assignments[0]["id"]
    ev = (await events("assignment.created"))[0]
    assert ev.department_id is not None and ev.payload["source_department_id"] == sales["id"]
    assert (await client.get("/api/v1/lessons", headers=eh)).json()["total"] == 1
    version = (await client.get(f"/api/v1/lessons/{lid}/versions/1", headers=eh)).json()
    assert all(
        "correct_option_key" not in b["payload"] and "correct_pairs" not in b["payload"]
        for b in version["blocks"]
    )
    assert (await client.get(f"/api/v1/assignments/{aid}", headers=oh)).status_code == 404
    assert (await client.post(f"/api/v1/assignments/{aid}/attempts", headers=oh)).status_code == 404

    attempt = (await client.post(f"/api/v1/assignments/{aid}/attempts", headers=eh)).json()
    assert attempt["status"] == "in_progress"
    same = (await client.post(f"/api/v1/assignments/{aid}/attempts", headers=eh)).json()
    assert same["id"] == attempt["id"]
    att = attempt["id"]

    nb = (await client.get(f"/api/v1/attempts/{att}/next-block", headers=eh)).json()
    assert nb["type"] == "text" and nb["total_blocks"] == 6
    blocks = version["blocks"]

    async def answer(block_id: str, payload: dict[str, Any], key: str) -> Any:
        return await client.post(
            f"/api/v1/attempts/{att}/answers",
            json={"block_id": block_id, "answer_payload": payload, "idempotency_key": key},
            headers=eh,
        )

    out_of_order = await answer(blocks[1]["id"], {"option_key": "b"}, "k0")
    assert out_of_order.status_code == 409
    viewed = await answer(blocks[0]["id"], {}, "k1")
    assert viewed.json() == {
        "answer_id": viewed.json()["answer_id"],
        "is_correct": None,
        "duplicate": False,
        "retried": False,
    }
    dup = await answer(blocks[0]["id"], {}, "k1")
    assert dup.json()["duplicate"] is True
    conflict = await answer(blocks[1]["id"], {"option_key": "b"}, "k1")
    assert conflict.status_code == 409
    bad_format = await answer(blocks[1]["id"], {"option_key": "zzz"}, "k2")
    assert bad_format.status_code == 422 and bad_format.json()["errors"][0]["code"] == "INVALID_OPTION_KEY"
    wrong = await answer(blocks[1]["id"], {"option_key": "a"}, "k3")
    assert wrong.json()["is_correct"] is False
    # retry_on_incorrect: next block is the wrong question again
    nb = (await client.get(f"/api/v1/attempts/{att}/next-block", headers=eh)).json()
    assert nb["block_id"] == blocks[1]["id"]
    retried = await answer(blocks[1]["id"], {"option_key": "b"}, "k4")
    assert retried.json() == {**retried.json(), "is_correct": True, "retried": True}
    assert (await answer(blocks[2]["id"], {"option_keys": ["c", "b"]}, "k5")).json()["is_correct"] is True
    dup_pairs = await answer(
        blocks[3]["id"],
        {"pairs": [{"left_key": "l1", "right_key": "r1"}, {"left_key": "l2", "right_key": "r1"}]},
        "k6",
    )
    assert dup_pairs.json()["errors"][0]["code"] == "DUPLICATE_PAIR_ITEMS"
    wrong_pairs = await answer(
        blocks[3]["id"],
        {"pairs": [{"left_key": "l1", "right_key": "r2"}, {"left_key": "l2", "right_key": "r1"}]},
        "k7",
    )
    assert wrong_pairs.json()["is_correct"] is False
    early = await client.post(f"/api/v1/attempts/{att}/complete", headers=eh)
    assert early.status_code == 409
    await answer(blocks[4]["id"], {}, "k8")
    await answer(blocks[5]["id"], {}, "k9")
    # wrong matching can still be retried before completion; skip it and complete
    done = await client.post(f"/api/v1/attempts/{att}/complete", headers=eh)
    assert done.status_code == 200
    assert (
        done.json()["status"] == "completed"
        and done.json()["score_percent"] == 66
        and done.json()["progress_percent"] == 100
    )
    assert (await client.post(f"/api/v1/attempts/{att}/complete", headers=eh)).json()["id"] == att
    review = (await client.get(f"/api/v1/attempts/{att}/review", headers=eh)).json()
    assert review["blocks"][1]["payload"]["correct_option_key"] == "b"
    assert review["blocks"][3]["answer"]["is_correct"] is False
    assert (await client.get(f"/api/v1/assignments/{aid}", headers=eh)).json()["status"] == "completed"
    assert (await client.post(f"/api/v1/assignments/{aid}/revoke", headers=org.h)).json()["errors"][0][
        "code"
    ] == "ASSIGNMENT_COMPLETED"

    # reviews: semi-anonymous
    assert (
        await client.post(f"/api/v1/lessons/{lid}/review", json={"rating": 5}, headers=oh)
    ).status_code in (404, 409)
    rv = await client.post(f"/api/v1/lessons/{lid}/review", json={"rating": 4, "comment": "  "}, headers=eh)
    assert rv.status_code == 200 and rv.json()["comment"] is None
    rv2 = await client.post(
        f"/api/v1/lessons/{lid}/review", json={"rating": 5, "comment": "Great"}, headers=eh
    )
    assert rv2.json()["id"] == rv.json()["id"] and rv2.json()["rating"] == 5
    listed = (await client.get(f"/api/v1/lessons/{lid}/reviews", headers=org.h)).json()
    assert listed["total"] == 1 and set(listed["items"][0]) == {
        "id",
        "rating",
        "comment",
        "created_at",
        "updated_at",
    }
    summary = (await client.get(f"/api/v1/lessons/{lid}/reviews/summary", headers=org.h)).json()
    assert summary["average_rating"] == 5.0 and summary["distribution"]["5"] == 1
    mine = (await client.get("/api/v1/me/reviews", headers=eh)).json()
    assert mine["items"][0]["lesson_title"] == lesson["title"]

    # dashboards & analytics
    dash = (await client.get("/api/v1/dashboard/employee", headers=eh)).json()
    assert dash["total"] == 1 and dash["assignments"][0]["score_percent"] == 66
    admin = (await client.get("/api/v1/dashboard/admin", headers=org.h)).json()
    assert (
        admin["active_employees"] == 3
        and admin["completed_assignments"] == 1
        and admin["lessons_by_status"]["published"] == 1
    )
    la = (await client.get(f"/api/v1/analytics/lessons/{lid}", headers=org.h)).json()
    assert (
        la["assigned_count"] == 1 and la["average_score_percent"] == 66.0 and la["detail"][0]["employee_name"]
    )
    rollup = (await client.get("/api/v1/analytics/departments", headers=org.h)).json()
    assert rollup["departments"][0]["completed"] == 1 and rollup["unassigned"]["active_employees"] == 2
    one = (await client.get(f"/api/v1/analytics/departments/{sales['id']}", headers=org.h)).json()
    assert one["assignments"] == 1 and one["children"] == []
    csv = await client.get("/api/v1/analytics/employees/export", headers=org.h)
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    assert (
        csv.text.splitlines()[0]
        == "employee_id,employee_name,department_path,assignment_status,progress_percent,score_percent"
    )
    assert len(csv.text.strip().splitlines()) == 4
    board = (await client.get("/api/v1/leaderboard", headers=eh)).json()
    assert (
        board[0]["employee_id"] == emp["id"] and board[0]["rank"] == 1 and board[0]["completed_lessons"] == 1
    )

    # in-app consumer: notifications + achievements
    async with get_sessionmaker()() as session:
        for event in await events():
            await handle_event(session, envelope(event))
        await session.commit()
    for event in await events("achievement.earned"):  # second pass for events emitted by the consumer
        async with get_sessionmaker()() as session:
            await handle_event(session, envelope(event))
            await session.commit()
    notes = (await client.get("/api/v1/notifications", headers=eh)).json()
    types = {n["type"] for n in notes["items"]}
    assert {"lesson_assigned", "lesson_completed", "account_activated", "achievement_earned"} <= types
    completed_note = next(n for n in notes["items"] if n["type"] == "lesson_completed")
    assert lesson["title"] in completed_note["body"] and "66%" in completed_note["body"]
    unread = (await client.get("/api/v1/notifications/unread-count", headers=eh)).json()["unread"]
    assert unread == notes["total"]
    first = notes["items"][0]["id"]
    assert (await client.post(f"/api/v1/notifications/{first}/read", headers=eh)).status_code == 204
    assert (await client.post(f"/api/v1/notifications/{first}/read", headers=eh)).status_code == 404
    assert (await client.post(f"/api/v1/notifications/{first}/read", headers=oh)).status_code == 404
    assert (await client.post("/api/v1/notifications/read-all", headers=eh)).json() == {"marked": unread - 1}
    async with get_sessionmaker()() as session:  # consumer is idempotent per (event_id, user_id)
        before = len((await session.scalars(select(Notification))).all())
        for event in await events():
            await handle_event(session, envelope(event))
        await session.commit()
        assert len((await session.scalars(select(Notification))).all()) == before
    admin_notes = {
        n["type"] for n in (await client.get("/api/v1/notifications", headers=org.h)).json()["items"]
    }
    assert {"employee_invited", "lesson_published", "lesson_reviewed"} <= admin_notes

    achievements = (await client.get("/api/v1/achievements/me", headers=eh)).json()
    by_id = {a["id"]: a for a in achievements["achievements"]}
    assert by_id["first_lesson"]["earned_levels"] == 1
    assert by_id["all_required_assignments"]["current_level"] == 1
    assert by_id["organization_number_one"]["current_rank"] == 1
    assert (
        by_id["lesson_milestones"]["next_level"] == 1
        and by_id["lesson_milestones"]["levels"][0]["progress_percent"] == 20
    )
    assert achievements["total_levels"] == 17


async def test_assignments_use_all_department_memberships(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    primary = await org.department("Primary")
    secondary = await org.department("Secondary")
    employee, eh = await org.employee("multi@example.com", department_id=primary["id"])
    lesson = await org.published_lesson()

    membership = await client.post(
        f"/api/v1/departments/{secondary['id']}/members/{employee['id']}", headers=org.h
    )
    assert membership.status_code == 201, membership.text
    assert set(membership.json()["department_ids"]) == {primary["id"], secondary["id"]}

    assigned_to_secondary = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": lesson["id"], "department_ids": [secondary["id"]]},
        headers=org.h,
    )
    assert assigned_to_secondary.status_code == 201, assigned_to_secondary.text
    assert [item["employee_id"] for item in assigned_to_secondary.json()] == [employee["id"]]

    another_lesson = await org.published_lesson()
    assigned_to_both = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": another_lesson["id"], "department_ids": [primary["id"], secondary["id"]]},
        headers=org.h,
    )
    assert assigned_to_both.status_code == 201, assigned_to_both.text
    assert [item["employee_id"] for item in assigned_to_both.json()] == [employee["id"]]

    for department in (primary, secondary):
        listed = await client.get(f"/api/v1/assignments?department_id={department['id']}", headers=org.h)
        assert listed.status_code == 200
        assert {item["lesson_id"] for item in listed.json()["items"]} == {
            lesson["id"], another_lesson["id"]
        }
    assert (await client.get("/api/v1/assignments", headers=eh)).json()["total"] == 2


async def test_revoke_and_course_assignment(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    course = (await client.post("/api/v1/courses", json={"title": "Onboarding"}, headers=org.h)).json()
    l1 = await org.published_lesson(course_id=course["id"])
    await org.published_lesson(course_id=course["id"])
    draft = (
        await client.post(
            "/api/v1/lessons", json={"title": "Draft", "course_id": course["id"]}, headers=org.h
        )
    ).json()
    emp, eh = await org.employee("e@example.com")
    assert (
        await client.post(
            "/api/v1/assignments", json={"lesson_id": draft["id"], "employee_ids": [emp["id"]]}, headers=org.h
        )
    ).json()["errors"][0]["code"] == "LESSON_NOT_PUBLISHED"
    created = (
        await client.post(
            "/api/v1/assignments",
            json={"course_id": course["id"], "employee_ids": [emp["id"]]},
            headers=org.h,
        )
    ).json()
    assert len(created) == 2
    assert len(await events("course.assigned")) == 1

    assert (await client.delete(f"/api/v1/courses/{course['id']}", headers=org.h)).status_code == 409
    blocked = await client.delete(f"/api/v1/lessons/{l1['id']}", headers=org.h)
    assert blocked.status_code == 409 and blocked.json()["errors"][0]["code"] == "ACTIVE_ASSIGNMENTS"

    target = next(a for a in created if a["lesson_id"] == l1["id"])
    attempt = (await client.post(f"/api/v1/assignments/{target['id']}/attempts", headers=eh)).json()
    revoked = await client.post(f"/api/v1/assignments/{target['id']}/revoke", headers=org.h)
    assert revoked.json()["status"] == "revoked"
    assert (await client.post(f"/api/v1/assignments/{target['id']}/revoke", headers=org.h)).json()[
        "status"
    ] == "revoked"
    assert (await client.get(f"/api/v1/attempts/{attempt['id']}/next-block", headers=eh)).status_code == 409
    assert (await client.delete(f"/api/v1/lessons/{l1['id']}", headers=org.h)).status_code == 204

    lst = (await client.get("/api/v1/assignments", headers=eh)).json()
    assert lst["total"] == 1
    all_ = (await client.get(f"/api/v1/assignments?employee_id={emp['id']}", headers=org.h)).json()
    assert all_["total"] == 1


async def test_methodist_grant(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    m, mh = await org.employee("methodist@example.com")
    assert (await client.post("/api/v1/lessons", json={"title": "x"}, headers=mh)).status_code == 403
    assert (await client.get("/api/v1/notification-templates", headers=mh)).status_code == 403
    await client.post(
        f"/api/v1/employees/{m['id']}/roles",
        json={"role_code": "methodist", "permissions": ["notification_templates:manage"]},
        headers=org.h,
    )
    lesson = (await client.post("/api/v1/lessons", json={"title": "By methodist"}, headers=mh)).json()
    await client.post(
        f"/api/v1/lessons/{lesson['id']}/blocks",
        json={
            "type": "question_single",
            "payload": {"prompt": "?", "options": {"a": "1", "b": "2"}, "correct_option_key": "a"},
        },
        headers=mh,
    )
    assert (await client.post(f"/api/v1/lessons/{lesson['id']}/publish", headers=mh)).status_code == 200
    detail = (await client.get(f"/api/v1/lessons/{lesson['id']}/versions/1", headers=mh)).json()
    assert detail["blocks"][0]["payload"]["correct_option_key"] == "a"  # content managers see keys
    assert (await client.get("/api/v1/notification-templates", headers=mh)).status_code == 200
    assert (await client.get("/api/v1/courses", headers=mh)).status_code == 200
    assert (await client.delete(f"/api/v1/courses/{lesson['id']}", headers=mh)).status_code == 403
