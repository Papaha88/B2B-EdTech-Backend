"""Offline lesson packages: what an employee's device may download and keep.

A package is the pinned version of an assigned lesson as the player shows it — blocks in order, answer keys
stripped — plus an explicit list of the resources the client must fetch separately (type, size and SHA-256,
so it can verify that a download is complete). Resources that cannot be stored on the device (external
or uploaded video, missing image) are listed too with `offline_available: false`, so the client shows a placeholder.

Only the assignment owner sees a package: the caller's own open assignment decides what is exposed.
"""

import hashlib
import uuid
from datetime import datetime
from typing import Literal

import msgspec
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.db.base import AssignmentStatus, BlockType, LessonStatus, utcnow
from app.db.models import Asset, Assignment, Block, Lesson, LessonVersion
from app.domains.lessons.blocks import strip_answer_keys, video_provider

PACKAGE_FORMAT = "v1"
OFFERED_STATUSES = (AssignmentStatus.assigned, AssignmentStatus.in_progress)


class OfflineBlock(msgspec.Struct, kw_only=True):
    id: str
    type: str
    position: int
    payload: dict[str, object]


class OfflineResource(msgspec.Struct, kw_only=True):
    resource_id: str
    block_id: str
    kind: Literal["image", "external_video", "video_file"]
    url: str | None
    mime_type: str | None
    size_bytes: int | None
    checksum_sha256: str | None
    provider: str | None
    offline_available: bool
    reason: Literal["missing", "external_provider", "streaming_only"] | None


class PackageAssignment(msgspec.Struct, kw_only=True):
    id: uuid.UUID
    status: str
    is_required: bool
    due_at: datetime | None


class PackageLesson(msgspec.Struct, kw_only=True):
    id: uuid.UUID
    title: str
    description: str | None
    tags: list[str]
    duration_seconds: int | None
    retry_on_incorrect: bool


class PackageVersion(msgspec.Struct, kw_only=True):
    id: uuid.UUID
    version_number: int
    published_at: datetime | None


class OfflinePackage(msgspec.Struct, kw_only=True):
    package_version: str
    generated_at: datetime
    assignment: PackageAssignment
    lesson: PackageLesson
    version: PackageVersion
    blocks: list[OfflineBlock]
    resources: list[OfflineResource]
    limitations: list[str]
    json_bytes: int
    resources_bytes: int
    total_bytes: int


class _Content(msgspec.Struct, kw_only=True):
    format: str
    version_id: str
    blocks: list[OfflineBlock]
    resources: list[OfflineResource]


def _type(block: Block) -> str:
    return str(block.type.value if isinstance(block.type, BlockType) else block.type)


def _resource(block: Block, assets: dict[uuid.UUID, Asset]) -> OfflineResource | None:
    kind = _type(block)
    if kind == BlockType.image:
        raw = str(block.payload.get("asset_id"))
        try:
            asset = assets.get(uuid.UUID(raw))
        except ValueError:
            asset = None
        if asset is None:
            return OfflineResource(
                resource_id=raw,
                block_id=str(block.id),
                kind="image",
                url=None,
                mime_type=None,
                size_bytes=None,
                checksum_sha256=None,
                provider=None,
                offline_available=False,
                reason="missing",
            )
        return OfflineResource(
            resource_id=str(asset.id),
            block_id=str(block.id),
            kind="image",
            url=f"/api/v1/lessons/images/{asset.id}",
            mime_type=asset.mime_type,
            size_bytes=asset.size_bytes,
            checksum_sha256=asset.checksum,
            provider=None,
            offline_available=True,
            reason=None,
        )
    if kind == BlockType.video_link:
        url = str(block.payload.get("url") or "")
        return OfflineResource(
            resource_id=f"video:{block.id}",
            block_id=str(block.id),
            kind="external_video",
            url=url,
            mime_type=None,
            size_bytes=None,
            checksum_sha256=None,
            provider=video_provider(url) or "external",
            offline_available=False,
            reason="external_provider",
        )
    if kind == BlockType.video_file:
        asset_id = str(block.payload.get("asset_id") or "")
        return OfflineResource(
            resource_id=asset_id,
            block_id=str(block.id),
            kind="video_file",
            url=f"/api/v1/lessons/videos/{asset_id}/playback",
            mime_type=None,
            size_bytes=None,
            checksum_sha256=None,
            provider=None,
            offline_available=False,
            reason="streaming_only",
        )
    return None


def build_package(
    *,
    assignment: Assignment,
    lesson: Lesson,
    version: LessonVersion,
    blocks: list[Block],
    assets: dict[uuid.UUID, Asset],
    now: datetime,
) -> OfflinePackage:
    """Assemble a package (pure: everything it needs is passed in)."""
    ordered = sorted(blocks, key=lambda b: (b.position, str(b.id)))
    package_blocks = [
        OfflineBlock(
            id=str(b.id), type=_type(b), position=b.position, payload=strip_answer_keys(dict(b.payload))
        )
        for b in ordered
    ]
    resources = [r for r in (_resource(b, assets) for b in ordered) if r is not None]
    limitations = sorted(
        {
            "external_video" if r.reason == "external_provider" else "missing_resource"
            for r in resources
            if not r.offline_available
        }
    )
    content = msgspec.json.encode(
        _Content(
            format=PACKAGE_FORMAT, version_id=str(version.id), blocks=package_blocks, resources=resources
        ),
        order="sorted",
    )
    resources_bytes = sum(r.size_bytes or 0 for r in resources if r.offline_available)
    return OfflinePackage(
        package_version=f"{PACKAGE_FORMAT}:" + hashlib.sha256(content).hexdigest()[:24],
        generated_at=now,
        assignment=PackageAssignment(
            id=assignment.id,
            status=str(assignment.status.value),
            is_required=assignment.is_required,
            due_at=assignment.due_at,
        ),
        lesson=PackageLesson(
            id=lesson.id,
            title=version.title,
            description=version.description,
            tags=list(lesson.tags or []),
            duration_seconds=version.duration_seconds,
            retry_on_incorrect=version.retry_on_incorrect,
        ),
        version=PackageVersion(
            id=version.id, version_number=version.version_number, published_at=version.published_at
        ),
        blocks=package_blocks,
        resources=resources,
        limitations=limitations,
        json_bytes=len(content),
        resources_bytes=resources_bytes,
        total_bytes=len(content) + resources_bytes,
    )


async def _offered(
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
        Lesson.status == LessonStatus.published,
    ]
    if assignment_id is not None:
        conditions.append(Assignment.id == assignment_id)
    total = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .where(*conditions)
    )
    stmt = (
        select(Assignment, Lesson, LessonVersion)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
        .where(*conditions)
        .order_by(Assignment.due_at.asc().nulls_last(), Assignment.created_at, Assignment.id)
        .offset(offset)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    return [(a, lesson, version) for a, lesson, version in rows], total or 0


async def _packages(
    session: AsyncSession, organization_id: uuid.UUID, rows: list[tuple[Assignment, Lesson, LessonVersion]]
) -> list[OfflinePackage]:
    if not rows:
        return []
    version_ids = [version.id for _, _, version in rows]
    blocks: dict[uuid.UUID, list[Block]] = {vid: [] for vid in version_ids}
    asset_ids: set[uuid.UUID] = set()
    for block in await session.scalars(select(Block).where(Block.lesson_version_id.in_(version_ids))):
        blocks[block.lesson_version_id].append(block)
        if _type(block) == BlockType.image:
            try:
                asset_ids.add(uuid.UUID(str(block.payload.get("asset_id"))))
            except ValueError:
                continue
    assets: dict[uuid.UUID, Asset] = {}
    if asset_ids:
        found = await session.scalars(
            select(Asset).where(Asset.id.in_(asset_ids), Asset.organization_id == organization_id)
        )
        assets = {a.id: a for a in found}
    now = utcnow()
    return [
        build_package(assignment=a, lesson=lesson, version=v, blocks=blocks[v.id], assets=assets, now=now)
        for a, lesson, v in rows
    ]


async def list_packages(
    session: AsyncSession, *, organization_id: uuid.UUID, employee_id: uuid.UUID, limit: int, offset: int
) -> tuple[list[OfflinePackage], int]:
    rows, total = await _offered(
        session, organization_id=organization_id, employee_id=employee_id, limit=limit, offset=offset
    )
    return await _packages(session, organization_id, rows), total


async def get_package(
    session: AsyncSession, *, organization_id: uuid.UUID, employee_id: uuid.UUID, assignment_id: uuid.UUID
) -> OfflinePackage:
    """The package of one of the caller's open assignments; anything else is a uniform 404."""
    rows, _ = await _offered(
        session, organization_id=organization_id, employee_id=employee_id, assignment_id=assignment_id
    )
    if not rows:
        raise NotFoundError("Assignment not found")
    return (await _packages(session, organization_id, rows))[0]
