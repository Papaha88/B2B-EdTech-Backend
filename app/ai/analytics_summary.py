"""Text analytics summary the admin analytics scenario answers from.

The model sees only this text, never raw tables, so what leaves the system is
explicit and bounded:

- organization totals (employees, assignments, completion, overdue, averages);
- per-lesson completion and average share of correct answers;
- employees behind schedule — name, department, number of overdue unfinished
  assignments, how long the oldest one is overdue and up to three lesson
  titles. No emails, no per-question answers, no scores of individuals.

Admin-only (the caller enforces it); everything is filtered by tenant.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignments.models import Assignment, Attempt
from app.departments.models import Department
from app.lessons.models import Lesson, LessonVersion
from app.users.models import User

OPEN_STATUSES = ("assigned", "in_progress")
TITLES_PER_EMPLOYEE = 3


def _pct(part: int, whole: int) -> float:
    return round(part * 100 / whole, 1) if whole else 0.0


async def build_analytics_summary(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    max_rows: int,
    now: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return ``(text, data)``: the summary for the model and its structured form."""
    now = now or datetime.now(timezone.utc)
    live = (Assignment.organization_id == organization_id, Assignment.status != "revoked")
    overdue = (
        Assignment.organization_id == organization_id,
        Assignment.status.in_(OPEN_STATUSES),
        Assignment.due_at.isnot(None),
        Assignment.due_at < now,
    )

    employees = (
        await session.execute(
            select(func.count())
            .select_from(User)
            .where(User.organization_id == organization_id, User.status == "active")
        )
    ).scalar_one()
    assignments, completed = (
        await session.execute(
            select(
                func.count(Assignment.id),
                func.count(Assignment.id).filter(Assignment.status == "completed"),
            ).where(*live)
        )
    ).one()
    overdue_count = (
        await session.execute(select(func.count()).select_from(Assignment).where(*overdue))
    ).scalar_one()
    avg_progress, avg_score = (
        await session.execute(
            select(func.avg(Attempt.progress_percent), func.avg(Attempt.score_percent))
            .join(Assignment, Assignment.id == Attempt.assignment_id)
            .where(*live, Attempt.status != "abandoned")
        )
    ).one()

    lesson_rows = (
        await session.execute(
            select(
                Lesson.id,
                Lesson.title,
                func.count(Assignment.id),
                func.count(Assignment.id).filter(Assignment.status == "completed"),
                func.avg(Attempt.score_percent).filter(Attempt.status == "completed"),
            )
            .select_from(Assignment)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .outerjoin(Attempt, Attempt.assignment_id == Assignment.id)
            .where(*live)
            .group_by(Lesson.id, Lesson.title)
            .order_by(func.count(Assignment.id).desc(), Lesson.title, Lesson.id)
            .limit(max_rows)
        )
    ).all()
    lessons = [
        {
            "lesson_id": str(lesson_id),
            "title": title,
            "assigned": assigned,
            "completed": done,
            "completion_percent": _pct(done, assigned),
            "average_correct_percent": round(float(score), 1) if score is not None else None,
        }
        for lesson_id, title, assigned, done, score in lesson_rows
    ]

    behind_total = (
        await session.execute(
            select(func.count(func.distinct(Assignment.employee_id)))
            .select_from(Assignment)
            .join(User, User.id == Assignment.employee_id)
            .where(*overdue, User.status == "active")
        )
    ).scalar_one()
    behind_rows = (
        await session.execute(
            select(
                User.id,
                User.first_name,
                User.last_name,
                Department.name,
                func.count(Assignment.id),
                func.min(Assignment.due_at),
            )
            .select_from(Assignment)
            .join(User, User.id == Assignment.employee_id)
            .outerjoin(Department, Department.id == User.department_id)
            .where(*overdue, User.status == "active")
            .group_by(User.id, User.first_name, User.last_name, Department.name)
            .order_by(func.count(Assignment.id).desc(), func.min(Assignment.due_at), User.id)
            .limit(max_rows)
        )
    ).all()

    titles: dict[uuid.UUID, list[str]] = {}
    if behind_rows:
        title_rows = await session.execute(
            select(Assignment.employee_id, LessonVersion.title)
            .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
            .where(*overdue, Assignment.employee_id.in_([r[0] for r in behind_rows]))
            .order_by(Assignment.due_at, Assignment.id)
        )
        for employee_id, title in title_rows:
            bucket = titles.setdefault(employee_id, [])
            if len(bucket) < TITLES_PER_EMPLOYEE:
                bucket.append(title)

    behind = [
        {
            "employee_id": str(user_id),
            "name": f"{first} {last}".strip(),
            "department": department,
            "overdue_assignments": count,
            "oldest_overdue_days": max((now - oldest).days, 0),
            "lessons": titles.get(user_id, []),
        }
        for user_id, first, last, department, count, oldest in behind_rows
    ]

    data: dict[str, Any] = {
        "as_of": now.isoformat(),
        "active_employees": employees,
        "assignments": assignments,
        "completed_assignments": completed,
        "completion_percent": _pct(completed, assignments),
        "overdue_assignments": overdue_count,
        "average_progress_percent": round(float(avg_progress or 0), 1),
        "average_correct_percent": round(float(avg_score), 1) if avg_score is not None else None,
        "lessons": lessons,
        "employees_behind": behind,
        "employees_behind_total": behind_total,
    }
    return render_summary(data), data


def render_summary(data: dict[str, Any]) -> str:
    """Plain-text form of the summary (this is what the model reads)."""
    score = data["average_correct_percent"]
    lines = [
        f"Analytics summary of the whole organization as of {data['as_of'][:10]} (UTC).",
        f"Active employees: {data['active_employees']}. "
        f"Assignments: {data['assignments']}, completed: {data['completed_assignments']} "
        f"({data['completion_percent']}%), overdue and unfinished: {data['overdue_assignments']}. "
        f"Average progress: {data['average_progress_percent']}%. "
        f"Average share of correct answers: {score if score is not None else 'n/a'}"
        f"{'%' if score is not None else ''}.",
        "",
        f"Lessons (up to {len(data['lessons'])} shown, most assigned first):",
    ]
    for lesson in data["lessons"] or []:
        correct = lesson["average_correct_percent"]
        lines.append(
            f'- "{lesson["title"]}": assigned {lesson["assigned"]}, completed {lesson["completed"]} '
            f'({lesson["completion_percent"]}%), average correct answers '
            f'{f"{correct}%" if correct is not None else "n/a (no completed attempts)"}'
        )
    if not data["lessons"]:
        lines.append("- no assignments yet")
    lines += [
        "",
        "Employees behind schedule (unfinished assignments past their deadline; "
        f"{data['employees_behind_total']} in total, {len(data['employees_behind'])} shown):",
    ]
    for person in data["employees_behind"]:
        where = f" ({person['department']})" if person["department"] else ""
        lines.append(
            f"- {person['name']}{where}: {person['overdue_assignments']} overdue, "
            f"oldest {person['oldest_overdue_days']} days late: "
            + ", ".join(f'"{t}"' for t in person["lessons"])
        )
    if not data["employees_behind"]:
        lines.append("- nobody is behind schedule")
    return "\n".join(lines)
