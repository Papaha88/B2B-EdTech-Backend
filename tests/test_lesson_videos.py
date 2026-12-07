"""Uploaded lesson videos: upload validation, `video_file` blocks, playback access and ranged streaming."""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from httpx import Response
from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.config import get_settings
from tests.conftest import Org, register
from tests.test_ai_assistant import assign

API = "/api/v1"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(range(256)) * 2
WEBM = b"\x1a\x45\xdf\xa3\x8b\x42\x86\x81\x01\x42\x82\x84webm" + bytes(range(200))
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def new_lesson(client: AsyncTestClient[Litestar], org: Org, title: str = "Video lesson") -> str:
    r = await client.post(f"{API}/lessons", json={"title": title}, headers=org.h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def upload(
    client: AsyncTestClient[Litestar],
    headers: dict[str, str],
    lesson_id: str,
    content: bytes = MP4,
    name: str = "clip.mp4",
    content_type: str = "video/mp4",
) -> Response:
    return await client.post(
        f"{API}/lessons/{lesson_id}/videos", files={"file": (name, content, content_type)}, headers=headers
    )


async def uploaded(client: AsyncTestClient[Litestar], org: Org, lesson_id: str, content: bytes = MP4) -> str:
    r = await upload(client, org.h, lesson_id, content)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def add_video_block(client: AsyncTestClient[Litestar], org: Org, lesson_id: str, asset_id: str) -> None:
    r = await client.post(
        f"{API}/lessons/{lesson_id}/blocks",
        json={"type": "video_file", "payload": {"asset_id": asset_id}},
        headers=org.h,
    )
    assert r.status_code == 201, r.text


async def published_video_lesson(
    client: AsyncTestClient[Litestar], org: Org, content: bytes = MP4
) -> tuple[str, str]:
    lesson_id = await new_lesson(client, org)
    asset_id = await uploaded(client, org, lesson_id, content)
    await add_video_block(client, org, lesson_id, asset_id)
    r = await client.post(f"{API}/lessons/{lesson_id}/publish", headers=org.h)
    assert r.status_code == 200, r.text
    return lesson_id, asset_id


async def playback(client: AsyncTestClient[Litestar], asset_id: str, headers: dict[str, str]) -> Response:
    return await client.get(f"{API}/lessons/videos/{asset_id}/playback", headers=headers)


def relative(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


async def stream_url(client: AsyncTestClient[Litestar], asset_id: str, headers: dict[str, str]) -> str:
    r = await playback(client, asset_id, headers)
    assert r.status_code == 200, r.text
    return relative(r.json()["url"])


def token_of(url: str) -> str:
    return parse_qs(urlsplit(url).query)["token"][0]


def stream_path(asset_id: str, token: str | None = None) -> str:
    base = f"{API}/lessons/videos/{asset_id}/stream"
    return f"{base}?{urlencode({'token': token})}" if token is not None else base


def assert_field_error(resp: Response, field: str, code: str) -> None:
    assert resp.status_code == 422, (code, resp.text)
    assert {"field": field, "code": code}.items() <= resp.json()["errors"][0].items(), resp.text


async def test_upload_detects_video_type_by_signature(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    lesson_id = await new_lesson(client, org)

    mp4 = await upload(client, org.h, lesson_id, MP4, name="clip.webm", content_type="text/plain")
    assert mp4.status_code == 201, mp4.text
    body = mp4.json()
    assert uuid.UUID(body["id"])
    assert body["mime_type"] == "video/mp4"
    assert body["size_bytes"] == len(MP4)
    assert body["checksum"] == hashlib.sha256(MP4).hexdigest()

    webm = await upload(client, org.h, lesson_id, WEBM, name="clip.mp4", content_type="video/mp4")
    assert webm.status_code == 201, webm.text
    assert webm.json()["mime_type"] == "video/webm"
    assert webm.json()["size_bytes"] == len(WEBM)
    assert webm.json()["id"] != body["id"]


async def test_upload_rejects_missing_empty_and_unsupported_files(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    lesson_id = await new_lesson(client, org)

    missing = await client.post(
        f"{API}/lessons/{lesson_id}/videos", files={"other": ("clip.mp4", MP4, "video/mp4")}, headers=org.h
    )
    assert_field_error(missing, "file", "FILE_REQUIRED")
    assert_field_error(await upload(client, org.h, lesson_id, b""), "file", "EMPTY_FILE")
    for content, name, content_type in (
        (PNG, "clip.mp4", "video/mp4"),
        (b"just some text, definitely not a video", "clip.webm", "video/webm"),
    ):
        resp = await upload(client, org.h, lesson_id, content, name=name, content_type=content_type)
        assert_field_error(resp, "file", "UNSUPPORTED_VIDEO_TYPE")


async def test_upload_size_limit_boundary(
    client: AsyncTestClient[Litestar], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    lesson_id = await new_lesson(client, org)
    monkeypatch.setattr(get_settings(), "lesson_video_max_file_size_bytes", len(MP4))

    at_limit = await upload(client, org.h, lesson_id, MP4)
    assert at_limit.status_code == 201, at_limit.text
    over_limit = await upload(client, org.h, lesson_id, MP4 + b"\x00")
    assert_field_error(over_limit, "file", "FILE_TOO_LARGE")


async def test_upload_requires_lesson_management(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client, "Alpha")
    other = await register(client, "Beta")
    lesson_id = await new_lesson(client, org)
    _, employee_h = await org.employee("learner@example.com")

    assert (await upload(client, {}, lesson_id)).status_code == 401
    assert (await upload(client, employee_h, lesson_id)).status_code in (403, 404)
    assert (await upload(client, other.h, lesson_id)).status_code in (403, 404)


async def test_video_file_block_requires_canonical_asset_id(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    lesson_id = await new_lesson(client, org)
    asset_id = await uploaded(client, org, lesson_id)

    block = await client.post(
        f"{API}/lessons/{lesson_id}/blocks",
        json={"type": "video_file", "payload": {"asset_id": asset_id}},
        headers=org.h,
    )
    assert block.status_code == 201, block.text
    assert block.json()["type"] == "video_file"
    assert block.json()["payload"] == {"asset_id": asset_id}

    unknown_id = str(uuid.uuid4())
    unknown = await client.post(
        f"{API}/lessons/{lesson_id}/blocks",
        json={"type": "video_file", "payload": {"asset_id": unknown_id}},
        headers=org.h,
    )
    assert unknown.status_code == 201, unknown.text
    assert unknown.json()["payload"] == {"asset_id": unknown_id}

    for bad in ("not-a-uuid", asset_id.replace("-", ""), f"{{{asset_id}}}", ""):
        resp = await client.post(
            f"{API}/lessons/{lesson_id}/blocks",
            json={"type": "video_file", "payload": {"asset_id": bad}},
            headers=org.h,
        )
        assert_field_error(resp, "payload.asset_id", "INVALID_ASSET_ID")


async def test_video_file_block_rejects_uppercase_asset_id(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    lesson_id = await new_lesson(client, org)
    asset_id = await uploaded(client, org, lesson_id)

    resp = await client.post(
        f"{API}/lessons/{lesson_id}/blocks",
        json={"type": "video_file", "payload": {"asset_id": asset_id.upper()}},
        headers=org.h,
    )
    assert_field_error(resp, "payload.asset_id", "INVALID_ASSET_ID")


async def test_playback_access_rules(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client, "Alpha")
    other = await register(client, "Beta")
    lesson_id, asset_id = await published_video_lesson(client, org)
    unused_asset_id = await uploaded(client, org, lesson_id, WEBM)
    image = await client.post(
        f"{API}/lessons/{lesson_id}/images", files={"file": ("a.png", PNG, "image/png")}, headers=org.h
    )
    assert image.status_code == 201, image.text
    draft_asset_id = await uploaded(client, org, await new_lesson(client, org, "Draft"))
    learner, learner_h = await org.employee("learner@example.com")
    _, outsider_h = await org.employee("outsider@example.com")
    methodist, methodist_h = await org.employee("methodist@example.com")
    r = await client.post(
        f"{API}/employees/{methodist['id']}/roles", json={"role_code": "methodist"}, headers=org.h
    )
    assert r.status_code in (200, 201), r.text

    assert (await playback(client, asset_id, {})).status_code == 401
    assert (await playback(client, str(uuid.uuid4()), org.h)).status_code == 404
    assert (await playback(client, asset_id, other.h)).status_code == 404
    assert (await playback(client, image.json()["id"], org.h)).status_code == 404
    assert (await playback(client, asset_id, outsider_h)).status_code == 404
    assert (await playback(client, asset_id, learner_h)).status_code == 404

    assert (await playback(client, asset_id, org.h)).status_code == 200
    assert (await playback(client, draft_asset_id, org.h)).status_code == 200
    assert (await playback(client, asset_id, methodist_h)).status_code == 200

    await assign(client, org, lesson_id, learner["id"])
    granted = await playback(client, asset_id, learner_h)
    assert granted.status_code == 200, granted.text
    streamed = await client.get(relative(granted.json()["url"]))
    assert streamed.status_code == 200 and streamed.content == MP4
    assert (await playback(client, unused_asset_id, learner_h)).status_code == 404
    assert (await playback(client, draft_asset_id, learner_h)).status_code == 404
    assert (await playback(client, asset_id, outsider_h)).status_code == 404


async def test_playback_issues_short_lived_tokenized_stream_url(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    _, mp4_id = await published_video_lesson(client, org, MP4)
    _, webm_id = await published_video_lesson(client, org, WEBM)

    resp = await playback(client, mp4_id, org.h)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    url = relative(body["url"])
    assert urlsplit(url).path == f"{API}/lessons/videos/{mp4_id}/stream"
    assert token_of(url)
    expires_at = datetime.fromisoformat(body["expires_at"])
    expected = datetime.now(UTC) + timedelta(minutes=240)
    assert expected - timedelta(minutes=1) <= expires_at <= expected + timedelta(minutes=1)

    full = await client.get(url)
    assert full.status_code == 200, full.text
    assert full.content == MP4
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-type"].split(";")[0] == "video/mp4"
    assert int(full.headers["content-length"]) == len(MP4)

    webm = await client.get(await stream_url(client, webm_id, org.h))
    assert webm.status_code == 200 and webm.content == WEBM
    assert webm.headers["content-type"].split(";")[0] == "video/webm"


async def test_stream_rejects_missing_invalid_and_foreign_tokens(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    _, asset_id = await published_video_lesson(client, org, MP4)
    _, other_asset_id = await published_video_lesson(client, org, WEBM)
    token = token_of(await stream_url(client, asset_id, org.h))
    middle = len(token) // 2
    tampered = token[:middle] + ("A" if token[middle] != "A" else "B") + token[middle + 1 :]

    assert (await client.get(stream_path(asset_id))).status_code == 401
    assert (await client.get(stream_path(asset_id, ""))).status_code == 401
    assert (await client.get(stream_path(asset_id, "garbage"))).status_code == 401
    assert (await client.get(stream_path(asset_id, tampered))).status_code == 401
    assert (await client.get(stream_path(other_asset_id, token))).status_code == 401
    assert (await client.get(stream_path(asset_id, token))).status_code == 200


@pytest.mark.parametrize(
    ("range_header", "start", "end"),
    [
        ("bytes=0-0", 0, 0),
        ("bytes=10-19", 10, 19),
        (f"bytes={len(MP4) - 1}-{len(MP4) - 1}", len(MP4) - 1, len(MP4) - 1),
        ("bytes=0-", 0, len(MP4) - 1),
        ("bytes=100-", 100, len(MP4) - 1),
        ("bytes=-1", len(MP4) - 1, len(MP4) - 1),
        ("bytes=-16", len(MP4) - 16, len(MP4) - 1),
        (f"bytes=10-{len(MP4) * 10}", 10, len(MP4) - 1),
    ],
)
async def test_stream_serves_byte_ranges(
    client: AsyncTestClient[Litestar], range_header: str, start: int, end: int
) -> None:
    org = await register(client)
    _, asset_id = await published_video_lesson(client, org, MP4)
    url = await stream_url(client, asset_id, org.h)

    resp = await client.get(url, headers={"Range": range_header})
    assert resp.status_code == 206, resp.text
    assert resp.content == MP4[start : end + 1]
    assert resp.headers["content-range"] == f"bytes {start}-{end}/{len(MP4)}"
    assert int(resp.headers["content-length"]) == end - start + 1
    assert resp.headers["content-type"].split(";")[0] == "video/mp4"


async def test_stream_rejects_expired_token(
    client: AsyncTestClient[Litestar], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    _, asset_id = await published_video_lesson(client, org, MP4)
    monkeypatch.setattr(get_settings(), "lesson_video_ticket_ttl_minutes", -1)

    url = await stream_url(client, asset_id, org.h)
    assert (await client.get(url)).status_code == 401


@pytest.mark.parametrize("range_header", ["bytes=0-1,5-6", "bytes=abc", "items=0-1", "bytes=9-3"])
async def test_stream_ignores_multiple_or_malformed_ranges(
    client: AsyncTestClient[Litestar], range_header: str
) -> None:
    org = await register(client)
    _, asset_id = await published_video_lesson(client, org, MP4)
    url = await stream_url(client, asset_id, org.h)

    resp = await client.get(url, headers={"Range": range_header})
    assert resp.status_code == 200, resp.text
    assert resp.content == MP4
    assert int(resp.headers["content-length"]) == len(MP4)


@pytest.mark.parametrize("start", [len(MP4), len(MP4) + 100])
async def test_stream_rejects_unsatisfiable_range(client: AsyncTestClient[Litestar], start: int) -> None:
    org = await register(client)
    _, asset_id = await published_video_lesson(client, org, MP4)
    url = await stream_url(client, asset_id, org.h)

    resp = await client.get(url, headers={"Range": f"bytes={start}-"})
    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{len(MP4)}"
