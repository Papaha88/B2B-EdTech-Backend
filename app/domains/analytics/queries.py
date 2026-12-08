"""Shared analytic queries over PostgreSQL (source of truth)."""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Subquery, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import AssignmentStatus, AttemptStatus, UserStatus
from app.db.models import Assignment, Attempt, Department, DepartmentMembership, User

EVENTUAL_CONSISTENCY_NOTE = "ClickHouse read models may lag PostgreSQL"


def latest_attempts() -> Subquery:
    """Latest non-abandoned attempt per assignment."""
    return (
        select(
            Attempt.assignment_id,
            Attempt.progress_percent,
            Attempt.score_percent,
            Attempt.status,
            Attempt.completed_at,
        )
        .where(Attempt.status != AttemptStatus.abandoned)
        .distinct(Attempt.assignment_id)
        .order_by(Attempt.assignment_id, Attempt.started_at.desc(), Attempt.id.desc())
        .subquery("latest_attempt")
    )


@dataclass(slots=True)
class Metrics:
    active_employees: int
    assignments: int
    completed: int
    average_progress_percent: float
    average_score_percent: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_employees": self.active_employees,
            "assignments": self.assignments,
            "completed": self.completed,
            "average_progress_percent": self.average_progress_percent,
            "average_score_percent": self.average_score_percent,
        }


async def metrics_for(
    session: AsyncSession, organization_id: uuid.UUID, *, path_prefix: str | None, unassigned: bool = False
) -> Metrics:
    """Metrics for users of a department subtree (path prefix) or users without a department."""
    user_filter = [User.organization_id == organization_id]
    if unassigned:
        extra_member = select(DepartmentMembership.user_id).where(
            DepartmentMembership.organization_id == organization_id
        )
        user_filter.append(
            User.department_id.is_(None) & ~User.id.in_(extra_member)
        )
        users = select(User.id).where(*user_filter)
    else:
        matching_department_ids = select(Department.id).where(
            Department.organization_id == organization_id,
            Department.path.startswith(path_prefix or "/"),
        )
        extra_member = select(DepartmentMembership.user_id).where(
            DepartmentMembership.organization_id == organization_id,
            DepartmentMembership.department_id.in_(matching_department_ids),
        )
        users = select(User.id).where(
            *user_filter,
            (User.department_id.in_(matching_department_ids)) | User.id.in_(extra_member),
        )
    users_sq = users.subquery()
    active = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.id.in_(select(users_sq.c.id)), User.status == UserStatus.active)
    )
    la = latest_attempts()
    row = (
        await session.execute(
            select(
                func.count(Assignment.id),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.completed),
                func.avg(func.coalesce(la.c.progress_percent, 0)),
                func.avg(la.c.score_percent).filter(la.c.status == AttemptStatus.completed),
            )
            .select_from(Assignment)
            .outerjoin(la, la.c.assignment_id == Assignment.id)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.employee_id.in_(select(users_sq.c.id)),
            )
        )
    ).one()
    return Metrics(
        active_employees=active or 0,
        assignments=row[0] or 0,
        completed=row[1] or 0,
        average_progress_percent=round(float(row[2] or 0), 1),
        average_score_percent=round(float(row[3]), 1) if row[3] is not None else None,
    )


async def leaderboard_rows(session: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    """Employees ranked by completed attempts: avg score desc, count desc, last completion asc, id."""
    avg_score = func.avg(Attempt.score_percent)
    completed_count = func.count(Attempt.id)
    last_completed = func.max(Attempt.completed_at)
    rows = (
        await session.execute(
            select(User.id, User.first_name, User.last_name, avg_score, completed_count, last_completed)
            .join(Attempt, and_(Attempt.employee_id == User.id, Attempt.status == AttemptStatus.completed))
            .where(User.organization_id == organization_id, User.status == UserStatus.active)
            .group_by(User.id, User.first_name, User.last_name)
            .order_by(
                case((avg_score.is_(None), 1), else_=0),
                avg_score.desc(),
                completed_count.desc(),
                last_completed.asc(),
                User.id,
            )
        )
    ).all()
    return [
        {
            "rank": index,
            "employee_id": r[0],
            "employee_name": f"{r[1]} {r[2]}".strip(),
            "score_percent": round(float(r[3])) if r[3] is not None else 0,
            "completed_lessons": r[4],
            "completed_at": r[5],
        }
        for index, r in enumerate(rows, start=1)
    ]
