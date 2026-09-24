"""Public/shared catalog endpoints for workspace-shared courses."""
from __future__ import annotations

import uuid
from typing import Optional

from litestar import Controller, get
from litestar.di import Provide
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import CourseResponse, PaginatedCourses
from app.infrastructure.db.engine import get_db_session
from app.lessons.models import Course
from app.auth.guards import load_user
from app.users.models import User


class CatalogController(Controller):
    path = "/catalog"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["catalog"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        workspace_id: Optional[uuid.UUID] = None,
        title: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> PaginatedCourses:
        # Simple public-facing catalog: courses that are attached to a workspace
        base = select(Course).where(Course.workspace_id.is_not(None))
        if workspace_id is not None:
            base = base.where(Course.workspace_id == workspace_id)
        if title:
            base = base.where(Course.title.ilike(f"%{title}%"))
        total = (await session.execute(select(base.subquery()).count())).scalar_one()
        result = await session.execute(base.order_by(Course.created_at, Course.id).limit(limit).offset(offset))
        items = [CourseResponse.model_validate(c, from_attributes=True) for c in result.scalars().all()]
        return PaginatedCourses(items=items, total=total, limit=limit, offset=offset)
