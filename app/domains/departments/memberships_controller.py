"""Organization membership limits configuration."""

import msgspec
from litestar import Controller, get, patch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import admin_guard
from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.models import Organization
from app.domains.departments.memberships import lock_organization


class MembershipLimits(Schema, kw_only=True):
    max_departments_per_employee: int | None
    max_projects_per_employee: int | None


class MembershipLimitsUpdate(Schema, kw_only=True):
    max_departments_per_employee: int | None | msgspec.UnsetType = msgspec.UNSET
    max_projects_per_employee: int | None | msgspec.UnsetType = msgspec.UNSET


class MembershipLimitsController(Controller):
    path = "/organization/membership-limits"
    tags = ["Organization"]
    guards = [admin_guard]

    @get("/")
    async def get_limits(self, db_session: AsyncSession, current_user: CurrentUser) -> MembershipLimits:
        organization = await db_session.scalar(
            select(Organization).where(Organization.id == current_user.organization_id)
        )
        if organization is None:
            raise ValidationError("Organization is unavailable")
        return MembershipLimits(
            max_departments_per_employee=organization.max_departments_per_employee,
            max_projects_per_employee=organization.max_projects_per_employee,
        )

    @patch("/")
    async def update_limits(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        data: MembershipLimitsUpdate,
    ) -> MembershipLimits:
        changes = {
            key: getattr(data, key)
            for key in data.__struct_fields__
            if getattr(data, key) is not msgspec.UNSET
        }
        for key, value in changes.items():
            if value is not None and (type(value) is not int or value < 1):
                raise ValidationError.single(
                    key, "INVALID_MEMBERSHIP_LIMIT", "Limit must be a positive integer or null"
                )
        organization = await lock_organization(db_session, current_user.organization_id)
        for key, value in changes.items():
            setattr(organization, key, value)
        await db_session.flush()
        return MembershipLimits(
            max_departments_per_employee=organization.max_departments_per_employee,
            max_projects_per_employee=organization.max_projects_per_employee,
        )
