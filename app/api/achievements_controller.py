"""Employee achievement endpoints."""

from __future__ import annotations

from litestar import Controller, get
from litestar.di import Provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.achievements.service import get_employee_achievements
from app.api.dtos import EmployeeAchievementsResponse
from app.auth.guards import load_user
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class AchievementsController(Controller):
    path = "/achievements"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["achievements"]

    @get("/me")
    async def mine(
        self, session: AsyncSession, user: User
    ) -> EmployeeAchievementsResponse:
        data = await get_employee_achievements(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
        )
        return EmployeeAchievementsResponse(**data)
