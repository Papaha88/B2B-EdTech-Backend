"""Server-computed facts for the `analytics` and `recommend` scenarios (the model never invents numbers)."""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, case, func, nulls_last, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import AssignmentStatus, AttemptStatus, LessonStatus, UserStatus, utcnow
from app.db.models import Assignment, Department, DepartmentMembership, Lesson, User
from app.domains.analytics.queries import latest_attempts

OPEN_STATUSES = (AssignmentStatus.assigned, AssignmentStatus.in_progress)
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def numbers_in(text: str) -> set[str]:
    return {f"{float(n.replace(',', '.')):g}" for n in NUMBER.findall(text)}


def _overdue(now: datetime):  # noqa: ANN202
    return or_(
        Assignment.status == AssignmentStatus.expired,
        and_(Assignment.status.in_(OPEN_STATUSES), Assignment.due_at.is_not(None), Assignment.due_at < now),
    )


async def company_summary(session: AsyncSession, organization_id: uuid.UUID) -> str:
    """Plain-text progress summary of one company. Every number here is computed from the database."""
    now = utcnow()
    org = Assignment.organization_id == organization_id
    active = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.organization_id == organization_id, User.status == UserStatus.active)
    )
    totals = (
        await session.execute(
            select(
                func.count(Assignment.id),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.completed),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.in_progress),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.assigned),
                func.count(Assignment.id).filter(_overdue(now)),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.revoked),
            ).where(org)
        )
    ).one()
    lines = [
        f"Сводка успеваемости компании на {now:%d.%m.%Y} (все числа посчитаны сервером).",
        f"Активных сотрудников: {active or 0}.",
        f"Назначений: {totals[0]}; завершено: {totals[1]}; в процессе: {totals[2]}; не начато: {totals[3]}; "
        f"просрочено: {totals[4]}; отозвано: {totals[5]}.",
    ]

    la = latest_attempts()
    lesson_rows = (
        await session.execute(
            select(
                Lesson.title,
                func.count(Assignment.id),
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.completed),
                func.avg(la.c.score_percent).filter(la.c.status == AttemptStatus.completed),
            )
            .join(Assignment, Assignment.lesson_id == Lesson.id)
            .outerjoin(la, la.c.assignment_id == Assignment.id)
            .where(org, Assignment.status != AssignmentStatus.revoked)
            .group_by(Lesson.id, Lesson.title)
            .order_by(func.count(Assignment.id).desc(), Lesson.title)
            .limit(30)
        )
    ).all()
    if lesson_rows:
        lines.append("Уроки (назначено / завершено / средний процент правильных ответов):")
        for title, assigned, completed, score in lesson_rows:
            shown = f"{round(float(score))}%" if score is not None else "нет данных"
            lines.append(f"- «{title}»: {assigned} / {completed} / {shown}")

    incomplete = func.count(Assignment.id).filter(
        Assignment.status.in_((*OPEN_STATUSES, AssignmentStatus.expired))
    )
    overdue = func.count(Assignment.id).filter(_overdue(now))
    primary_membership = DepartmentMembership.__table__.alias("summary_department_membership")
    people = (
        await session.execute(
            select(
                User.first_name,
                User.last_name,
                Department.name,
                incomplete,
                overdue,
                func.count(Assignment.id).filter(Assignment.status == AssignmentStatus.completed),
            )
            .join(Assignment, Assignment.employee_id == User.id)
            .outerjoin(
                primary_membership,
                (primary_membership.c.user_id == User.id)
                & (primary_membership.c.organization_id == organization_id),
            )
            .outerjoin(
                Department,
                Department.id == func.coalesce(primary_membership.c.department_id, User.department_id),
            )
            .where(org, User.status == UserStatus.active)
            .group_by(User.id, User.first_name, User.last_name, Department.name)
            .having(incomplete > 0)
            .order_by(overdue.desc(), incomplete.desc(), User.last_name, User.id)
            .limit(20)
        )
    ).all()
    if people:
        lines.append("Сотрудники с незавершёнными назначениями (не завершено / просрочено / завершено):")
        for first, last, dept, open_count, overdue_count, done in people:
            where = f" ({dept})" if dept else ""
            lines.append(f"- {first} {last}{where}: {open_count} / {overdue_count} / {done}")
    else:
        lines.append("Сотрудников с незавершёнными назначениями нет.")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Candidate:
    lesson_id: uuid.UUID
    title: str
    status: str
    due_at: datetime | None
    is_required: bool
    overdue: bool

    def line(self) -> str:
        due = f"срок до {self.due_at:%d.%m.%Y}" if self.due_at else "без срока"
        flags = [due]
        if self.overdue:
            flags.append("срок прошёл")
        if self.is_required:
            flags.append("обязательный")
        flags.append("уже начат" if self.status == AssignmentStatus.in_progress else "не начат")
        return f"«{self.title}» ({', '.join(flags)})"


async def recommendation_candidates(
    session: AsyncSession, organization_id: uuid.UUID, employee_id: uuid.UUID, limit: int = 5
) -> list[Candidate]:
    """Unfinished published lessons assigned to the employee: nearest deadline first, then required, started."""
    now = utcnow()
    rows = (
        await session.execute(
            select(Assignment, Lesson.title)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.employee_id == employee_id,
                Assignment.status.in_(OPEN_STATUSES),
                Lesson.status == LessonStatus.published,
            )
            .order_by(
                nulls_last(Assignment.due_at.asc()),
                Assignment.is_required.desc(),
                case((Assignment.status == AssignmentStatus.in_progress, 0), else_=1),
                Assignment.created_at,
                Assignment.id,
            )
        )
    ).all()
    seen: set[uuid.UUID] = set()
    result: list[Candidate] = []
    for assignment, title in rows:
        if assignment.lesson_id in seen:
            continue
        seen.add(assignment.lesson_id)
        result.append(
            Candidate(
                lesson_id=assignment.lesson_id,
                title=title,
                status=assignment.status,
                due_at=assignment.due_at,
                is_required=assignment.is_required,
                overdue=assignment.due_at is not None and assignment.due_at < now,
            )
        )
        if len(result) >= limit:
            break
    return result
