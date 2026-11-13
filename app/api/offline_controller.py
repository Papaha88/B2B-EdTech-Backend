"""Offline mode: downloadable lesson packages for the signed-in employee."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get
from litestar.di import Provide
from litestar.params import Parameter
from litestar.response import Response
from litestar.connection import Request
from sqlalchemy.ext.asyncio import AsyncSession

from datetime import datetime, timezone

from app.api.dtos import OfflineManifestResponse, OfflinePackageResponse
from app.auth.guards import load_user
from app.infrastructure.db.engine import get_db_session
from app.offline.service import get_offline_package, list_offline_lessons
from app.users.models import User


class OfflineController(Controller):
    path = "/offline"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["offline"]

    @get("/lessons")
    async def manifest(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 50,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> OfflineManifestResponse:
        """Lessons the caller can download for offline use, with versions and sizes.

        One item per open assignment (assigned / in progress) of a published lesson.
        An assignment missing from the list (revoked, completed, expired, lesson
        withdrawn) must be removed from the device. Items carry no lesson content —
        fetch ``package_url`` for that.
        """
        items, total = await list_offline_lessons(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            limit=limit,
            offset=offset,
        )
        return OfflineManifestResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )

    @get("/lessons/{assignment_id:uuid}")
    async def package(
        self,
        request: Request,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> Response[OfflinePackageResponse]:
        """The full package of one of the caller's assignments.

        Blocks are exactly what the player shows (answer keys are never included).
        ``resources`` lists every file the client must download separately, with
        its size and SHA-256; entries with ``offline_available: false`` (external
        video, missing file) cannot be stored and must be shown as a placeholder.
        ``ETag`` is the ``package_version``: send it in ``If-None-Match`` to get
        ``304`` when the stored copy is current.
        """
        data = await get_offline_package(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            assignment_id=assignment_id,
        )
        etag = f'"{data["package_version"]}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        tags = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
        if etag in tags:
            return Response(content=None, status_code=304, headers=headers)
        return Response(content=OfflinePackageResponse(**data), headers=headers)
