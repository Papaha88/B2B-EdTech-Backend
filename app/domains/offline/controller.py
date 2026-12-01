"""Offline mode: downloadable lesson packages of the signed-in employee."""

import uuid
from datetime import datetime
from typing import Annotated

from litestar import Controller, Request, Response, get
from litestar.datastructures import State
from litestar.params import Parameter
from litestar.security.jwt import Token
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import utcnow
from app.domains.offline.service import OfflinePackage, get_package, list_packages


class OfflineManifestItem(Schema, kw_only=True):
    assignment_id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_version_id: uuid.UUID
    title: str
    description: str | None
    status: str
    is_required: bool
    due_at: datetime | None
    package_version: str
    package_url: str
    blocks_count: int
    resources_count: int
    downloadable_resources_count: int
    limitations: list[str]
    json_bytes: int
    resources_bytes: int
    total_bytes: int


class OfflineManifest(Schema, kw_only=True):
    items: list[OfflineManifestItem]
    total: int
    limit: int
    offset: int
    generated_at: datetime


def _item(package: OfflinePackage) -> OfflineManifestItem:
    return OfflineManifestItem(
        assignment_id=package.assignment.id,
        lesson_id=package.lesson.id,
        lesson_version_id=package.version.id,
        title=package.lesson.title,
        description=package.lesson.description,
        status=package.assignment.status,
        is_required=package.assignment.is_required,
        due_at=package.assignment.due_at,
        package_version=package.package_version,
        package_url=f"/api/v1/offline/lessons/{package.assignment.id}",
        blocks_count=len(package.blocks),
        resources_count=len(package.resources),
        downloadable_resources_count=sum(1 for r in package.resources if r.offline_available),
        limitations=package.limitations,
        json_bytes=package.json_bytes,
        resources_bytes=package.resources_bytes,
        total_bytes=package.total_bytes,
    )


class OfflineController(Controller):
    path = "/offline"
    tags = ["Offline"]

    @get("/lessons", summary="Lessons the caller can download for offline use")
    async def manifest(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 50,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> OfflineManifest:
        """One item per open assignment (assigned / in progress) of a published lesson, without its content.
        An assignment missing from the list (revoked, completed, expired, lesson withdrawn) must be removed
        from the device; fetch `package_url` for the content."""
        packages, total = await list_packages(
            db_session,
            organization_id=current_user.organization_id,
            employee_id=current_user.id,
            limit=limit,
            offset=offset,
        )
        return OfflineManifest(
            items=[_item(p) for p in packages], total=total, limit=limit, offset=offset, generated_at=utcnow()
        )

    @get("/lessons/{assignment_id:uuid}", summary="The offline package of one of the caller's assignments")
    async def package(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        assignment_id: uuid.UUID,
        request: Request[CurrentUser, Token, State],
    ) -> Response[OfflinePackage | None]:
        """Blocks exactly as the player shows them (never with answer keys). `resources` lists every file to
        download separately with its size and SHA-256; `offline_available: false` entries (external video,
        missing file) are shown as placeholders. `ETag` is the `package_version`: send it in `If-None-Match`
        to get 304 while the stored copy is current."""
        package = await get_package(
            db_session,
            organization_id=current_user.organization_id,
            employee_id=current_user.id,
            assignment_id=assignment_id,
        )
        etag = f'"{package.package_version}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        sent = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
        if etag in sent:
            return Response(content=None, status_code=304, headers=headers)
        return Response(content=package, headers=headers)
