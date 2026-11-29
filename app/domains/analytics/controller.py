"""Dashboards, analytics rollups, CSV export, leaderboard, achievements."""

import csv
import io
import uuid
from datetime import datetime
from typing import Annotated

import msgspec
from litestar import Controller, Response, get
from litestar.params import Parameter
from sqlalchemy import func, nulls_last, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.auth import admin_guard
from app.core.errors import ForbiddenError, NotFoundError
from app.core.permissions import CurrentUser, get_department, require_permission
from app.core.schemas import Limit, Offset, Schema
from app.db.base import AssignmentStatus, DepartmentStatus, LessonStatus, UserStatus
from app.db.models import Assignment, Department, Lesson, User
from app.domains.analytics.achievements import build_progress, compute_metrics
from app.domains.analytics.queries import (
    EVENTUAL_CONSISTENCY_NOTE,
    latest_attempts,
    leaderboard_rows,
    metrics_for,
)
from app.domains.departments.service import name_paths

# ------------------------------------------------------------------ contracts


class EmployeeDashboardItem(Schema, kw_only=True):
    assignment_id: uuid.UUID
    lesson_id: uuid.UUID
    due_at: datetime | None
    is_required: bool
    status: AssignmentStatus
    progress_percent: int
    score_percent: int | None


class EmployeeDashboard(Schema, kw_only=True):
    assignments: list[EmployeeDashboardItem]
    total: int
    limit: int
    offset: int


class LessonsByStatus(Schema, kw_only=True):
    draft: int
    published: int
    archived: int


class AdminDashboard(Schema, kw_only=True):
    active_employees: int
    lessons: int
    lessons_by_status: LessonsByStatus
    assignments: int
    completed_assignments: int
    average_progress_percent: float
    departments: int


class LessonAnalyticsRow(Schema, kw_only=True):
    employee_id: uuid.UUID
    employee_name: str
    assignment_status: AssignmentStatus
    progress_percent: int
    score_percent: int | None


class LessonAnalytics(Schema, kw_only=True):
    lesson_id: uuid.UUID
    assigned_count: int
    completed_count: int
    average_progress_percent: float
    average_score_percent: float | None
    detail: list[LessonAnalyticsRow]
    eventual_consistency_note: str


class MetricsBlock(Schema, kw_only=True):
    active_employees: int
    assignments: int
    completed: int
    average_progress_percent: float
    average_score_percent: float | None


class DepartmentMetrics(MetricsBlock, kw_only=True):
    department_id: uuid.UUID
    name: str
    status: DepartmentStatus


class DepartmentsRollup(Schema, kw_only=True):
    departments: list[DepartmentMetrics]
    unassigned: MetricsBlock
    eventual_consistency_note: str


class DepartmentRollup(DepartmentMetrics, kw_only=True):
    children: list[DepartmentMetrics]
    eventual_consistency_note: str


class LeaderboardRow(Schema, kw_only=True):
    rank: int
    employee_id: uuid.UUID
    employee_name: str
    score_percent: int
    completed_lessons: int
    completed_at: datetime | None


class AchievementLevel(Schema, kw_only=True):
    level: int
    title: str
    target: int
    progress: float
    progress_percent: float
    achieved: bool


class AchievementProgress(Schema, kw_only=True):
    id: str
    title: str
    description: str
    current_value: float
    current_rank: int | None
    unit: str
    earned_levels: int
    current_level: int
    next_level: int | None
    levels: list[AchievementLevel]


class AchievementsResponse(Schema, kw_only=True):
    employee_id: uuid.UUID
    earned_levels: int
    total_levels: int
    achievements: list[AchievementProgress]


# ------------------------------------------------------------------ helpers


async def _department_metrics(
    session: AsyncSession, org_id: uuid.UUID, dept: Department
) -> DepartmentMetrics:
    m = await metrics_for(session, org_id, path_prefix=dept.path)
    return DepartmentMetrics(department_id=dept.id, name=dept.name, status=dept.status, **m.as_dict())


async def _department_rollup(session: AsyncSession, org_id: uuid.UUID, dept: Department) -> DepartmentRollup:
    own = await _department_metrics(session, org_id, dept)
    children = await session.scalars(
        select(Department).where(Department.parent_id == dept.id).order_by(Department.name, Department.id)
    )
    return DepartmentRollup(
        **{f: getattr(own, f) for f in own.__struct_fields__},
        children=[await _department_metrics(session, org_id, c) for c in children],
        eventual_consistency_note=EVENTUAL_CONSISTENCY_NOTE,
    )


# ------------------------------------------------------------------ controllers


class DashboardController(Controller):
    path = "/dashboard"
    tags = ["Dashboards"]

    @get("/employee")
    async def employee(
        self, db_session: AsyncSession, current_user: CurrentUser, limit: Limit = 20, offset: Offset = 0
    ) -> EmployeeDashboard:
        base = select(Assignment).where(
            Assignment.employee_id == current_user.id,
            Assignment.organization_id == current_user.organization_id,
        )
        total = await db_session.scalar(select(func.count()).select_from(base.subquery()))
        page = (
            base.order_by(nulls_last(Assignment.due_at.asc()), Assignment.created_at, Assignment.id)
            .limit(limit)
            .offset(offset)
            .subquery()
        )
        la = latest_attempts()
        rows = (
            await db_session.execute(
                select(page, la.c.progress_percent, la.c.score_percent)
                .outerjoin(la, la.c.assignment_id == page.c.id)
                .order_by(nulls_last(page.c.due_at.asc()), page.c.created_at, page.c.id)
            )
        ).all()
        return EmployeeDashboard(
            assignments=[
                EmployeeDashboardItem(
                    assignment_id=r.id,
                    lesson_id=r.lesson_id,
                    due_at=r.due_at,
                    is_required=r.is_required,
                    status=r.status,
                    progress_percent=r.progress_percent or 0,
                    score_percent=r.score_percent,
                )
                for r in rows
            ],
            total=total or 0,
            limit=limit,
            offset=offset,
        )

    @get("/admin", guards=[admin_guard])
    async def admin(self, db_session: AsyncSession, current_user: CurrentUser) -> AdminDashboard:
        org_id = current_user.organization_id
        active = await db_session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.organization_id == org_id, User.status == UserStatus.active)
        )
        by_status = dict(
            (
                await db_session.execute(
                    select(Lesson.status, func.count())
                    .where(Lesson.organization_id == org_id)
                    .group_by(Lesson.status)
                )
            ).all()
        )
        la = latest_attempts()
        totals = (
            await db_session.execute(
                select(
                    func.count(Assignment.id),
                    func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.completed),
                    func.avg(func.coalesce(la.c.progress_percent, 0)),
                )
                .select_from(Assignment)
                .outerjoin(la, la.c.assignment_id == Assignment.id)
                .where(Assignment.organization_id == org_id)
            )
        ).one()
        departments = await db_session.scalar(
            select(func.count())
            .select_from(Department)
            .where(Department.organization_id == org_id, Department.status == DepartmentStatus.active)
        )
        return AdminDashboard(
            active_employees=active or 0,
            lessons=sum(by_status.values()),
            lessons_by_status=LessonsByStatus(
                draft=by_status.get(LessonStatus.draft, 0),
                published=by_status.get(LessonStatus.published, 0),
                archived=by_status.get(LessonStatus.archived, 0),
            ),
            assignments=totals[0] or 0,
            completed_assignments=totals[1] or 0,
            average_progress_percent=round(float(totals[2] or 0), 1),
            departments=departments or 0,
        )


class AnalyticsController(Controller):
    path = "/analytics"
    tags = ["Analytics"]

    @get("/lessons/{lesson_id:uuid}", guards=[admin_guard])
    async def lesson(
        self, db_session: AsyncSession, current_user: CurrentUser, lesson_id: uuid.UUID
    ) -> LessonAnalytics:
        org_id = current_user.organization_id
        lesson = await db_session.get(Lesson, lesson_id)
        if lesson is None:
            raise NotFoundError("Lesson not found")
        has_assignments = await db_session.scalar(
            select(Assignment.id)
            .where(Assignment.lesson_id == lesson.id, Assignment.organization_id == org_id)
            .limit(1)
        )
        if lesson.organization_id != org_id and has_assignments is None:
            raise NotFoundError("Lesson not found")
        la = latest_attempts()
        rows = (
            await db_session.execute(
                select(
                    Assignment,
                    User.first_name,
                    User.last_name,
                    la.c.progress_percent,
                    la.c.score_percent,
                    la.c.status,
                )
                .join(User, User.id == Assignment.employee_id)
                .outerjoin(la, la.c.assignment_id == Assignment.id)
                .where(Assignment.lesson_id == lesson.id, Assignment.organization_id == org_id)
                .order_by(User.last_name, User.first_name, User.id, Assignment.created_at)
            )
        ).all()
        detail = [
            LessonAnalyticsRow(
                employee_id=a.employee_id,
                employee_name=f"{first} {last}".strip(),
                assignment_status=a.status,
                progress_percent=progress or 0,
                score_percent=score,
            )
            for a, first, last, progress, score, _ in rows
        ]
        scores = [score for *_, score, status in rows if score is not None and status == "completed"]
        return LessonAnalytics(
            lesson_id=lesson.id,
            assigned_count=len(rows),
            completed_count=sum(1 for a, *_ in rows if a.status == AssignmentStatus.completed),
            average_progress_percent=round(sum(d.progress_percent for d in detail) / len(detail), 1)
            if detail
            else 0.0,
            average_score_percent=round(sum(scores) / len(scores), 1) if scores else None,
            detail=detail,
            eventual_consistency_note=EVENTUAL_CONSISTENCY_NOTE,
        )

    @get("/departments")
    async def departments(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID | None = None
    ) -> DepartmentsRollup | DepartmentRollup:
        org_id = current_user.organization_id
        if not current_user.is_admin:
            if department_id is None:
                raise ForbiddenError("department_id is required for scoped access")
            await require_permission(
                db_session, current_user, "analytics:read:department", department_id=department_id
            )
            return await _department_rollup(
                db_session, org_id, await get_department(db_session, org_id, department_id)
            )
        if department_id is not None:
            return await _department_rollup(
                db_session, org_id, await get_department(db_session, org_id, department_id)
            )
        roots = await db_session.scalars(
            select(Department)
            .where(Department.organization_id == org_id, Department.parent_id.is_(None))
            .order_by(Department.name, Department.id)
        )
        unassigned = await metrics_for(db_session, org_id, path_prefix=None, unassigned=True)
        return DepartmentsRollup(
            departments=[await _department_metrics(db_session, org_id, d) for d in roots],
            unassigned=MetricsBlock(**unassigned.as_dict()),
            eventual_consistency_note=EVENTUAL_CONSISTENCY_NOTE,
        )

    @get("/departments/{department_id:uuid}")
    async def department(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentRollup:
        await require_permission(
            db_session, current_user, "analytics:read:department", department_id=department_id
        )
        dept = await get_department(db_session, current_user.organization_id, department_id)
        return await _department_rollup(db_session, current_user.organization_id, dept)

    @get("/employees/export", guards=[admin_guard], media_type="text/csv")
    async def export(self, db_session: AsyncSession, current_user: CurrentUser) -> Response[str]:
        org_id = current_user.organization_id
        la = latest_attempts()
        rows = (
            await db_session.execute(
                select(
                    User.id,
                    User.first_name,
                    User.last_name,
                    User.department_id,
                    Assignment.status,
                    la.c.progress_percent,
                    la.c.score_percent,
                )
                .outerjoin(
                    Assignment, (Assignment.employee_id == User.id) & (Assignment.organization_id == org_id)
                )
                .outerjoin(la, la.c.assignment_id == Assignment.id)
                .where(User.organization_id == org_id)
                .order_by(User.last_name, User.first_name, User.id, Assignment.created_at)
            )
        ).all()
        paths = await name_paths(db_session, {r.department_id for r in rows if r.department_id})
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "employee_id",
                "employee_name",
                "department_path",
                "assignment_status",
                "progress_percent",
                "score_percent",
            ]
        )
        for r in rows:
            name = f"{r.first_name} {r.last_name}".strip()
            if name[:1] in ("=", "+", "-", "@"):
                name = "'" + name  # CSV formula injection guard
            writer.writerow(
                [
                    str(r.id),
                    name,
                    paths.get(r.department_id, "") if r.department_id else "",
                    r.status.value if r.status else "",
                    (r.progress_percent or 0) if r.status else "",
                    r.score_percent if r.score_percent is not None else "",
                ]
            )
        record_action(
            db_session,
            organization_id=org_id,
            actor_id=current_user.id,
            action="data.exported",
            target_type="report",
            target_id="employees-report",
            metadata={"rows": len(rows)},
        )
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=employees-report.csv"},
        )


class GamificationController(Controller):
    path = "/"
    tags = ["Gamification"]

    @get("/leaderboard")
    async def leaderboard(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
    ) -> list[LeaderboardRow]:
        if not (current_user.is_admin or current_user.role_code == "employee"):
            raise ForbiddenError("Insufficient permissions")
        rows = await leaderboard_rows(db_session, current_user.organization_id)
        return msgspec.convert(rows[:limit], list[LeaderboardRow])

    @get("/achievements/me")
    async def my_achievements(
        self, db_session: AsyncSession, current_user: CurrentUser
    ) -> AchievementsResponse:
        metrics = await compute_metrics(db_session, current_user.organization_id, current_user.id)
        return msgspec.convert(build_progress(current_user.id, metrics), AchievementsResponse)
