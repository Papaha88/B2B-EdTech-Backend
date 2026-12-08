"""The caller's personal space, the organization space and the administrator's audited export."""

import uuid

from litestar import Controller, Response, get, post
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import CurrentUser
from app.domains.knowledge_base import access, personal_export, spaces, special_spaces, views
from app.domains.knowledge_base.schemas import PersonalSpaceExport, SpaceResponse


async def _response(session: AsyncSession, user: CurrentUser, space_id: uuid.UUID) -> SpaceResponse:
    items = {item.space.id: item for item in await spaces.list_visible(session, user)}
    return views.space(items[space_id])


class KBPersonalController(Controller):
    path = "/kb"
    tags = ["Knowledge base"]

    @get("/personal", summary="The caller's personal space (created on first use, visible only to its owner)")
    async def personal(self, db_session: AsyncSession, current_user: CurrentUser) -> SpaceResponse:
        space = await special_spaces.personal_space(db_session, current_user)
        await access.get_space(db_session, current_user, space.id)
        return await _response(db_session, current_user, space.id)

    @get(
        "/organization",
        summary="The organization space with company-wide agent rules and skills (created on first use)",
    )
    async def organization(self, db_session: AsyncSession, current_user: CurrentUser) -> SpaceResponse:
        space = await special_spaces.organization_space(db_session, current_user.organization_id)
        await access.get_space(db_session, current_user, space.id)
        return await _response(db_session, current_user, space.id)

    @post(
        "/personal/export",
        status_code=200,
        media_type="application/zip",
        summary="Export an employee's personal space as Markdown (organization administrator, audited)",
    )
    async def export(
        self, db_session: AsyncSession, current_user: CurrentUser, data: PersonalSpaceExport
    ) -> Response[bytes]:
        content = await personal_export.export(
            db_session, current_user, user_id=data.user_id, reason=data.reason
        )
        return Response(
            content=content,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="personal-space-{data.user_id}.zip"'},
        )
