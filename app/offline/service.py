"""Offline lesson packages: what an employee's device may download and keep.

A package is the pinned version of an assigned lesson as the player would show
it — blocks in order, correct answers stripped — plus an explicit list of the
resources the client must fetch separately (with type, size and SHA-256 so it
can verify that a download is complete). Resources that cannot be stored on the
device (external video) are listed too, flagged ``offline_available: false``, so
the client shows a placeholder and never counts them as downloaded.

Nothing here is for anyone but the assignment owner: the caller's own assignment
decides what is exposed, and answer keys never leave the server.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import NotFoundError
from app.assignments.models import Assignment
from app.lessons.models import Asset, Block, Lesson, LessonVersion
from app.lessons.validation import strip_correct_answers

PACKAGE_FORMAT = "v1"
# Assignments that can still be taken (completed/expired/revoked are not offered).
OFFERED_STATUSES = ("assigned", "in_progress")

# Hosts of block type ``video_link`` (see lessons.validation): streaming
# platforms that do not allow saving their video for offline playback.
VIDEO_PROVIDERS = {
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "vimeo.com": "vimeo",
    "rutube.ru": "rutube",
}


def video_provider(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for suffix, name in VIDEO_PROVIDERS.items():
        if host == suffix or host.endswith("." + suffix):
            return name
    return "external"


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _image_url(asset_id: str) -> str:
    return f"/api/v1/lessons/images/{asset_id}"


def build_package(
    *,
    assignment: Assignment,
    lesson: Lesson,
    version: LessonVersion,
    blocks: list[Block],
    assets: dict[uuid.UUID, Asset],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the package dict (pure: all data is passed in)."""
    package_blocks: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []

    for block in sorted(blocks, key=lambda b: b.position):
        package_blocks.append(
            {
                "id": str(block.id),
                "type": block.type,
                "position": block.position,
                "payload": strip_correct_answers(block.payload, block.type),
            }
        )
        if block.type == "image":
            raw = block.payload.get("asset_id")
            try:
                asset = assets.get(uuid.UUID(str(raw)))
            except ValueError:
                asset = None
            if asset is None:
                resources.append(
                    {
                        "resource_id": str(raw),
                        "block_id": str(block.id),
                        "kind": "image",
                        "url": None,
                        "mime_type": None,
                        "size_bytes": None,
                        "checksum_sha256": None,
                        "provider": None,
                        "offline_available": False,
                        "reason": "missing",
                    }
                )
            else:
                resources.append(
                    {
                        "resource_id": str(asset.id),
                        "block_id": str(block.id),
                        "kind": "image",
                        "url": _image_url(str(asset.id)),
                        "mime_type": asset.mime_type,
                        "size_bytes": asset.size_bytes,
                        "checksum_sha256": asset.checksum,
                        "provider": None,
                        "offline_available": True,
                        "reason": None,
                    }
                )
        elif block.type == "video_link":
            url = str(block.payload.get("url", ""))
            resources.append(
                {
                    "resource_id": f"video:{block.id}",
                    "block_id": str(block.id),
                    "kind": "external_video",
                    "url": url,
                    "mime_type": None,
                    "size_bytes": None,
                    "checksum_sha256": None,
                    "provider": video_provider(url),
                    "offline_available": False,
                    "reason": "external_provider",
                }
            )

    limitations = sorted(
        {
            "external_video" if r["reason"] == "external_provider" else "missing_resource"
            for r in resources
            if not r["offline_available"]
        }
    )
    content = {
        "format": PACKAGE_FORMAT,
        "version_id": str(version.id),
        "blocks": package_blocks,
        "resources": resources,
    }
    package_version = f"{PACKAGE_FORMAT}:" + hashlib.sha256(canonical_json(content)).hexdigest()[:24]
    downloadable = [r for r in resources if r["offline_available"]]
    json_bytes = len(canonical_json(content))
    resource_bytes = sum(r["size_bytes"] or 0 for r in downloadable)

    return {
        "package_version": package_version,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "assignment": {
            "id": str(assignment.id),
            "status": assignment.status,
            "is_required": assignment.is_required,
            "due_at": assignment.due_at.isoformat() if assignment.due_at else None,
        },
        "lesson": {
            "id": str(lesson.id),
            "title": version.title,
            "description": version.description,
            "tags": lesson.tags or [],
            "duration_seconds": version.duration_seconds,
            "retry_on_incorrect": version.retry_on_incorrect,
        },
        "version": {
            "id": str(version.id),
            "version_number": version.version_number,
            "published_at": version.published_at.isoformat() if version.published_at else None,
        },
        "blocks": package_blocks,
        "resources": resources,
        "limitations": limitations,
        "json_bytes": json_bytes,
        "resources_bytes": resource_bytes,
        "total_bytes": json_bytes + resource_bytes,
    }


async def _offered_rows(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    assignment_id: uuid.UUID | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[tuple[Assignment, Lesson, LessonVersion]], int]:
    conditions = [
        Assignment.organization_id == organization_id,
        Assignment.employee_id == employee_id,
        Assignment.status.in_(OFFERED_STATUSES),
        Lesson.status == "published",
    ]
    if assignment_id is not None:
        conditions.append(Assignment.id == assignment_id)
    base = (
        select(Assignment, Lesson, LessonVersion)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
        .where(*conditions)
    )
    total = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .where(*conditions)
        )
    ).scalar_one()
    stmt = base.order_by(Assignment.due_at.nulls_last(), Assignment.created_at, Assignment.id).offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    return [(a, lsn, v) for a, lsn, v in rows], total


async def _build_for_rows(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    rows: list[tuple[Assignment, Lesson, LessonVersion]],
) -> list[dict[str, Any]]:
    if not rows:
        return []
    version_ids = [v.id for _, _, v in rows]
    blocks_by_version: dict[uuid.UUID, list[Block]] = {vid: [] for vid in version_ids}
    asset_ids: set[uuid.UUID] = set()
    for block in (
        await session.execute(select(Block).where(Block.lesson_version_id.in_(version_ids)))
    ).scalars():
        blocks_by_version[block.lesson_version_id].append(block)
        if block.type == "image":
            try:
                asset_ids.add(uuid.UUID(str(block.payload.get("asset_id"))))
            except ValueError:
                pass
    assets: dict[uuid.UUID, Asset] = {}
    if asset_ids:
        # Same tenant rule as GET /lessons/images/{id}: other tenants' assets are not served.
        found = await session.execute(
            select(Asset).where(Asset.id.in_(asset_ids), Asset.organization_id == organization_id)
        )
        assets = {a.id: a for a in found.scalars()}
    now = datetime.now(timezone.utc)
    return [
        build_package(
            assignment=a, lesson=lsn, version=v, blocks=blocks_by_version[v.id], assets=assets, now=now
        )
        for a, lsn, v in rows
    ]


async def list_offline_lessons(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Manifest items for the caller's downloadable assignments (no block content)."""
    rows, total = await _offered_rows(
        session, organization_id=organization_id, employee_id=employee_id, limit=limit, offset=offset
    )
    packages = await _build_for_rows(session, organization_id=organization_id, rows=rows)
    items = []
    for pkg in packages:
        resources = pkg["resources"]
        items.append(
            {
                "assignment_id": pkg["assignment"]["id"],
                "lesson_id": pkg["lesson"]["id"],
                "lesson_version_id": pkg["version"]["id"],
                "title": pkg["lesson"]["title"],
                "description": pkg["lesson"]["description"],
                "status": pkg["assignment"]["status"],
                "is_required": pkg["assignment"]["is_required"],
                "due_at": pkg["assignment"]["due_at"],
                "package_version": pkg["package_version"],
                "package_url": f"/api/v1/offline/lessons/{pkg['assignment']['id']}",
                "blocks_count": len(pkg["blocks"]),
                "resources_count": len(resources),
                "downloadable_resources_count": sum(1 for r in resources if r["offline_available"]),
                "limitations": pkg["limitations"],
                "json_bytes": pkg["json_bytes"],
                "resources_bytes": pkg["resources_bytes"],
                "total_bytes": pkg["total_bytes"],
            }
        )
    return items, total


async def get_offline_package(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    assignment_id: uuid.UUID,
) -> dict[str, Any]:
    """Full package of one of the caller's assignments; anything else is a uniform 404."""
    rows, _ = await _offered_rows(
        session,
        organization_id=organization_id,
        employee_id=employee_id,
        assignment_id=assignment_id,
    )
    if not rows:
        raise NotFoundError("Assignment not found")
    (package,) = await _build_for_rows(session, organization_id=organization_id, rows=rows)
    return package
