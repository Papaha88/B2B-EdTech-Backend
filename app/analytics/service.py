"""Analytics read models: PostgreSQL source of truth + ClickHouse batch writer."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from clickhouse_driver import Client as ClickHouseClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.infrastructure.config import get_settings
from app.lessons.models import Block, Lesson, LessonVersion
from app.users.models import User

logger = logging.getLogger(__name__)

CLICKHOUSE_DDL = [
    """
    CREATE TABLE IF NOT EXISTS edtech_analytics.events
    (
        event_id UUID,
        event_type String,
        event_version UInt8,
        occurred_at DateTime64(3, 'UTC'),
        actor_id Nullable(UUID),
        organization_id Nullable(UUID),
        aggregate_type String,
        aggregate_id UUID,
        payload String
    )
    ENGINE = ReplacingMergeTree()
    ORDER BY event_id
    """
]


def get_clickhouse_client(*, database: str | None = None) -> ClickHouseClient:
    settings = get_settings()
    return ClickHouseClient(
        host=settings.clickhouse_host,
        port=settings.clickhouse_port,
        user=settings.clickhouse_user,
        password=settings.clickhouse_password.get_secret_value(),
        database=database if database is not None else settings.clickhouse_database,
    )


def ensure_clickhouse_schema() -> None:
    # Connect without a database first: it may not exist yet
    client = ClickHouseClient(
        host=get_settings().clickhouse_host,
        port=get_settings().clickhouse_port,
        user=get_settings().clickhouse_user,
        password=get_settings().clickhouse_password.get_secret_value(),
    )
    try:
        client.execute(f"CREATE DATABASE IF NOT EXISTS {get_settings().clickhouse_database}")
        for ddl in CLICKHOUSE_DDL:
            client.execute(ddl)
    finally:
        client.disconnect()


def insert_events_batch(rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    client = get_clickhouse_client()
    try:
        client.execute(
            f"INSERT INTO {get_settings().clickhouse_database}.events "
            "(event_id, event_type, event_version, occurred_at, actor_id, "
            "organization_id, aggregate_type, aggregate_id, payload) VALUES",
            rows,
        )
    finally:
        client.disconnect()


# --- Dashboard / analytics read models (PostgreSQL: source of truth) ---


async def lesson_analytics(
    session: AsyncSession, *, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> dict[str, Any]:
    """Per-lesson metrics from PostgreSQL (source of truth)."""
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or lesson.organization_id != organization_id:
        from app.api.errors import NotFoundError

        raise NotFoundError("Lesson not found")

    assigned = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.lesson_id == lesson_id,
            )
        )
    ).scalar_one()
    completed = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.lesson_id == lesson_id,
                Assignment.status == "completed",
            )
        )
    ).scalar_one()
    avg_progress = (
        await session.execute(
            select(func.avg(Attempt.progress_percent))
            .join(Assignment, Attempt.assignment_id == Assignment.id)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.lesson_id == lesson_id,
            )
        )
    ).scalar_one()
    avg_score = (
        await session.execute(
            select(func.avg(Attempt.score_percent))
            .join(Assignment, Attempt.assignment_id == Assignment.id)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.lesson_id == lesson_id,
                Attempt.score_percent.isnot(None),
            )
        )
    ).scalar_one()

    # Per-employee detail (one row per assignment: pick the latest attempt)
    detail_result = await session.execute(
        select(User, Assignment, Attempt)
        .join(Assignment, Assignment.employee_id == User.id)
        .outerjoin(
            Attempt,
            (Attempt.assignment_id == Assignment.id)
            & (Attempt.status != "abandoned"),
        )
        .where(
            Assignment.organization_id == organization_id,
            Assignment.lesson_id == lesson_id,
        )
        .order_by(User.last_name, User.first_name, Attempt.started_at.desc())
    )
    seen_assignments: set[uuid.UUID] = set()
    detail = []
    for user, assignment, attempt in detail_result:
        if assignment.id in seen_assignments:
            continue  # keep only the latest attempt row per assignment
        seen_assignments.add(assignment.id)
        detail.append(
            {
                "employee_id": str(user.id),
                "employee_name": f"{user.first_name} {user.last_name}",
                "assignment_status": assignment.status,
                "progress_percent": attempt.progress_percent if attempt else 0,
                "score_percent": attempt.score_percent if attempt else None,
            }
        )
    return {
        "lesson_id": str(lesson_id),
        "assigned_count": assigned,
        "completed_count": completed,
        "average_progress_percent": round(float(avg_progress or 0), 1),
        "average_score_percent": round(float(avg_score), 1) if avg_score is not None else None,
        "detail": detail,
        "eventual_consistency_note": "ClickHouse read models may lag PostgreSQL",
    }


async def admin_dashboard(
    session: AsyncSession, *, organization_id: uuid.UUID
) -> dict[str, Any]:
    employees = (
        await session.execute(
            select(func.count())
            .select_from(User)
            .where(User.organization_id == organization_id, User.status == "active")
        )
    ).scalar_one()
    lessons_by_status_result = await session.execute(
        select(Lesson.status, func.count())
        .where(Lesson.organization_id == organization_id)
        .group_by(Lesson.status)
    )
    lessons_by_status = {status: count for status, count in lessons_by_status_result}
    lessons = sum(lessons_by_status.values())
    assignments = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .where(Assignment.organization_id == organization_id)
        )
    ).scalar_one()
    completed = (
        await session.execute(
            select(func.count())
            .select_from(Assignment)
            .where(
                Assignment.organization_id == organization_id,
                Assignment.status == "completed",
            )
        )
    ).scalar_one()
    avg_progress = (
        await session.execute(
            select(func.avg(Attempt.progress_percent))
            .join(Assignment, Attempt.assignment_id == Assignment.id)
            .where(Assignment.organization_id == organization_id)
        )
    ).scalar_one()
    return {
        "active_employees": employees,
        "lessons": lessons,
        "lessons_by_status": lessons_by_status,
        "assignments": assignments,
        "completed_assignments": completed,
        "average_progress_percent": round(float(avg_progress or 0), 1),
    }


async def employee_dashboard(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    total_result = await session.execute(
        select(func.count())
        .select_from(Assignment)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
        )
    )
    total = total_result.scalar_one()
    # Paginate assignments first, then join attempts: applying LIMIT to the
    # outer-joined row set could split one assignment across pages.
    assignments_result = await session.execute(
        select(Assignment)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
        )
        .order_by(Assignment.due_at.nulls_last(), Assignment.created_at, Assignment.id)
        .offset(offset)
        .limit(limit)
    )
    assignments = list(assignments_result.scalars())
    attempts_by_assignment: dict[uuid.UUID, Attempt] = {}
    if assignments:
        attempts_result = await session.execute(
            select(Attempt)
            .where(
                Attempt.assignment_id.in_([a.id for a in assignments]),
                Attempt.status != "abandoned",
            )
            .order_by(Attempt.started_at.desc())
        )
        for attempt in attempts_result.scalars():
            attempts_by_assignment.setdefault(attempt.assignment_id, attempt)
    items = []
    for assignment in assignments:
        attempt = attempts_by_assignment.get(assignment.id)
        items.append(
            {
                "assignment_id": str(assignment.id),
                "lesson_id": str(assignment.lesson_id),
                "due_at": assignment.due_at.isoformat() if assignment.due_at else None,
                "is_required": assignment.is_required,
                "status": assignment.status,
                "progress_percent": attempt.progress_percent if attempt else 0,
                "score_percent": attempt.score_percent if attempt else None,
            }
        )
    return {"assignments": items, "total": total, "limit": limit, "offset": offset}


async def leaderboard(
    session: AsyncSession, *, organization_id: uuid.UUID, limit: int = 20
) -> list[dict[str, Any]]:
    """Rank employees (not attempts): avg score, completed lessons, stable tie-breakers."""
    result = await session.execute(
        select(
            User,
            func.count(Attempt.id).label("completed_count"),
            func.avg(Attempt.score_percent).label("avg_score"),
            func.max(Attempt.completed_at).label("last_completed_at"),
        )
        .join(Attempt, Attempt.employee_id == User.id)
        .where(
            User.organization_id == organization_id,
            Attempt.status == "completed",
        )
        .group_by(User.id)
        .order_by(
            func.avg(Attempt.score_percent).desc(),
            func.count(Attempt.id).desc(),
            func.max(Attempt.completed_at),
            User.id,
        )
        .limit(limit)
    )
    return [
        {
            "rank": index,
            "employee_id": str(user.id),
            "employee_name": f"{user.first_name} {user.last_name}",
            "score_percent": int(round(avg_score)) if avg_score is not None else None,
            "completed_lessons": completed_count,
            "completed_at": last_completed_at.isoformat()
            if last_completed_at is not None
            else None,
        }
        for index, (user, completed_count, avg_score, last_completed_at) in enumerate(
            result, start=1
        )
    ]


async def employees_report_csv(
    session: AsyncSession, *, organization_id: uuid.UUID
) -> str:
    """Tenant-scoped CSV report of employee progress.

    Includes employees without assignments (left join): the report is about
    employees, not only about assigned ones.
    """
    result = await session.execute(
        select(User, Assignment, Attempt)
        .outerjoin(
            Assignment,
            (Assignment.employee_id == User.id)
            & (Assignment.organization_id == organization_id),
        )
        .outerjoin(
            Attempt,
            (Attempt.assignment_id == Assignment.id)
            & (Attempt.status != "abandoned"),
        )
        .where(User.organization_id == organization_id)
        .order_by(User.email, Assignment.created_at, Attempt.started_at.desc())
    )
    import csv
    import io

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["employee_id", "employee_name", "assignment_status", "progress_percent", "score_percent"]
    )
    seen_assignments: set[uuid.UUID] = set()
    for user, assignment, attempt in result:
        if assignment.id in seen_assignments:
            continue  # keep only the latest attempt row per assignment
        seen_assignments.add(assignment.id)
        name = f"{user.first_name} {user.last_name}"
        writer.writerow(
            [
                user.id,
                name,
                assignment.status,
                attempt.progress_percent if attempt else 0,
                attempt.score_percent if attempt else "",
            ]
        )
    return output.getvalue()
