"""Employee achievement definitions and progress calculations."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignments.models import Assignment, Attempt
from app.users.models import User

ACHIEVEMENTS = (
    {
        "id": "first_lesson",
        "title": "Первый урок",
        "description": "Завершите свой первый урок.",
        "metric": "completed_lessons",
        "unit": "уроков",
        "levels": (("Первый урок", 1),),
    },
    {
        "id": "lesson_milestones",
        "title": "На пути знаний",
        "description": "Завершайте уроки и открывайте новые уровни.",
        "metric": "completed_lessons",
        "unit": "уроков",
        "levels": (
            ("Пять уроков", 5),
            ("Десять уроков", 10),
            ("Двадцать пять уроков", 25),
            ("Пятьдесят уроков", 50),
            ("Семьдесят пять уроков", 75),
        ),
    },
    {
        "id": "learning_streak",
        "title": "Учебный ритм",
        "description": "Завершайте хотя бы один урок каждый день подряд.",
        "metric": "longest_streak",
        "unit": "дней подряд",
        "levels": (("Три дня подряд", 3), ("Семь дней подряд", 7), ("Тридцать дней подряд", 30)),
    },
    {
        "id": "perfect_lessons",
        "title": "Безупречно",
        "description": "Получайте 100% за завершённые уроки.",
        "metric": "perfect_lessons",
        "unit": "уроков на 100%",
        "levels": (("Пять идеальных уроков", 5), ("Двадцать идеальных уроков", 20)),
    },
    {
        "id": "average_score_90",
        "title": "Стабильное мастерство",
        "description": "Получите средний балл не ниже 90% по всем завершённым урокам.",
        "metric": "average_score",
        "unit": "% среднего балла",
        "levels": (("Средний балл 90%", 90),),
    },
    {
        "id": "same_day_completion",
        "title": "Сразу в дело",
        "description": "Завершите урок в календарный день его назначения.",
        "metric": "completed_on_assignment_day",
        "unit": "уроков в день назначения",
        "levels": (("Урок в день назначения", 1),),
    },
    {
        "id": "all_required_assignments",
        "title": "На все сто",
        "description": "Завершите все обязательные назначения.",
        "metric": "required_completion_percent",
        "unit": "% обязательных назначений",
        "levels": (("Все обязательные назначения", 100),),
    },
    {
        "id": "organization_top_three",
        "title": "В тройке лидеров",
        "description": "Войдите в топ-3 рейтинга своей организации.",
        "metric": "ranking_position",
        "unit": "место в рейтинге организации",
        "comparison": "at_most",
        "levels": (("Топ-3", 3),),
    },
    {
        "id": "organization_number_one",
        "title": "Лидер организации",
        "description": "Займите первое место в рейтинге организации.",
        "metric": "ranking_position",
        "unit": "место в рейтинге организации",
        "comparison": "at_most",
        "levels": (("Первое место", 1),),
    },
    {
        "id": "comeback",
        "title": "Сила возвращения",
        "description": "Завершите урок после незавершённой попытки.",
        "metric": "completed_after_abandoning",
        "unit": "урок после незавершённой попытки",
        "levels": (("Урок завершён после перерыва", 1),),
    },
)


def _longest_consecutive_streak(completion_dates: list[date]) -> int:
    unique_dates = sorted(set(completion_dates))
    if not unique_dates:
        return 0

    longest = current = 1
    previous = unique_dates[0]
    for completed_on in unique_dates[1:]:
        if completed_on == previous + timedelta(days=1):
            current += 1
            longest = max(longest, current)
        else:
            current = 1
        previous = completed_on
    return longest


def _progress_percent(
    *, value: int, target: int, comparison: str, achieved: bool
) -> int:
    if achieved:
        return 100
    if comparison == "at_most" and value > 0:
        return min(99, int(target / value * 100))
    return min(99, int(value / target * 100))


def build_achievement_progress(
    *,
    completed_lessons: int,
    perfect_lessons: int,
    average_score: float | None,
    completed_on_assignment_day: int = 0,
    required_completion_percent: int = 0,
    ranking_position: int | None = None,
    longest_streak: int = 0,
    completed_after_abandoning: int = 0,
) -> dict[str, Any]:
    values = {
        "completed_lessons": completed_lessons,
        "perfect_lessons": perfect_lessons,
        "average_score": int(average_score or 0),
        "completed_on_assignment_day": completed_on_assignment_day,
        "required_completion_percent": required_completion_percent,
        "ranking_position": ranking_position or 0,
        "longest_streak": longest_streak,
        "completed_after_abandoning": completed_after_abandoning,
    }
    achievements = []
    total_levels = 0
    earned_levels = 0

    for definition in ACHIEVEMENTS:
        current_value = values[definition["metric"]]
        comparison = definition.get("comparison", "at_least")
        levels = []
        achieved_count = 0
        next_level = None
        for level_number, (title, target) in enumerate(definition["levels"], start=1):
            has_ranking_position = (
                definition["metric"] != "ranking_position"
                or ranking_position is not None
            )
            achieved = has_ranking_position and (
                current_value <= target
                if comparison == "at_most"
                else current_value >= target
            )
            achieved_count += int(achieved)
            total_levels += 1
            earned_levels += int(achieved)
            if not achieved and next_level is None:
                next_level = level_number

            if definition["metric"] == "ranking_position":
                progress = (
                    target
                    if achieved
                    else min(target, int(target * target / current_value))
                    if current_value > 0
                    else 0
                )
            else:
                progress = min(current_value, target)
            levels.append(
                {
                    "level": level_number,
                    "title": title,
                    "target": target,
                    "progress": progress,
                    "progress_percent": _progress_percent(
                        value=current_value,
                        target=target,
                        comparison=comparison,
                        achieved=achieved,
                    ),
                    "achieved": achieved,
                }
            )
        achievements.append(
            {
                "id": definition["id"],
                "title": definition["title"],
                "description": definition["description"],
                "current_value": current_value,
                "current_rank": ranking_position
                if definition["metric"] == "ranking_position"
                else None,
                "unit": definition["unit"],
                "earned_levels": achieved_count,
                "current_level": achieved_count,
                "next_level": next_level,
                "levels": levels,
            }
        )

    return {
        "earned_levels": earned_levels,
        "total_levels": total_levels,
        "achievements": achievements,
    }


async def get_employee_achievements(
    session: AsyncSession, *, organization_id: uuid.UUID, employee_id: uuid.UUID
) -> dict[str, Any]:
    """Return progress for one employee, scoped to their organization."""
    ranked_attempts = (
        select(
            Attempt.assignment_id.label("assignment_id"),
            Attempt.score_percent.label("score_percent"),
            Attempt.completed_at.label("completed_at"),
            func.row_number()
            .over(
                partition_by=Attempt.assignment_id,
                order_by=(Attempt.completed_at.desc(), Attempt.id),
            )
            .label("attempt_number"),
        )
        .where(Attempt.status == "completed")
        .subquery()
    )
    attempt_history = (
        select(
            Attempt.assignment_id.label("assignment_id"),
            func.max(case((Attempt.status == "abandoned", 1), else_=0)).label(
                "has_abandoned_attempt"
            ),
        )
        .group_by(Attempt.assignment_id)
        .subquery()
    )
    best_attempts = (
        select(
            Attempt.assignment_id.label("assignment_id"),
            func.max(Attempt.score_percent).label("best_score"),
        )
        .where(Attempt.status == "completed")
        .group_by(Attempt.assignment_id)
        .subquery()
    )
    completed_on_assignment_day = (
        select(Attempt.assignment_id.label("assignment_id"))
        .join(Assignment, Assignment.id == Attempt.assignment_id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
            Assignment.status == "completed",
            Attempt.status == "completed",
            func.date(func.timezone("UTC", Attempt.completed_at))
            == func.date(func.timezone("UTC", Assignment.created_at)),
        )
        .distinct()
        .subquery()
    )
    result = await session.execute(
        select(
            func.count(func.distinct(Assignment.id))
            .filter(Assignment.status == "completed")
            .label("completed_lessons"),
            func.count(func.distinct(Assignment.id))
            .filter(
                and_(
                    Assignment.status == "completed",
                    best_attempts.c.best_score == 100,
                )
            )
            .label("perfect_lessons"),
            func.avg(ranked_attempts.c.score_percent)
            .filter(Assignment.status == "completed")
            .label("average_score"),
            func.count(func.distinct(Assignment.id))
            .filter(
                and_(
                    Assignment.status == "completed",
                    Assignment.id.in_(
                        select(completed_on_assignment_day.c.assignment_id)
                    ),
                )
            )
            .label("completed_on_assignment_day"),
            func.count(func.distinct(Assignment.id))
            .filter(
                and_(
                    Assignment.is_required.is_(True),
                    Assignment.status == "completed",
                )
            )
            .label("completed_required"),
            func.count(func.distinct(Assignment.id))
            .filter(
                and_(
                    Assignment.is_required.is_(True),
                    Assignment.status != "revoked",
                )
            )
            .label("total_required"),
            func.count(func.distinct(Assignment.id))
            .filter(
                and_(
                    Assignment.status == "completed",
                    attempt_history.c.has_abandoned_attempt == 1,
                    ranked_attempts.c.attempt_number == 1,
                )
            )
            .label("completed_after_abandoning"),
        )
        .select_from(Assignment)
        .outerjoin(
            ranked_attempts,
            and_(
                ranked_attempts.c.assignment_id == Assignment.id,
                ranked_attempts.c.attempt_number == 1,
            ),
        )
        .outerjoin(best_attempts, best_attempts.c.assignment_id == Assignment.id)
        .outerjoin(attempt_history, attempt_history.c.assignment_id == Assignment.id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
        )
    )
    (
        completed_lessons,
        perfect_lessons,
        average_score,
        completed_on_assignment_day,
        completed_required,
        total_required,
        completed_after_abandoning,
    ) = result.one()

    completion_dates_result = await session.execute(
        select(
            func.date(func.timezone("UTC", Attempt.completed_at)).distinct()
        )
        .join(Assignment, Assignment.id == Attempt.assignment_id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
            Assignment.status == "completed",
            Attempt.status == "completed",
        )
    )
    completion_dates = [
        value if isinstance(value, date) else date.fromisoformat(str(value))
        for value in completion_dates_result.scalars()
    ]

    ranking = (
        select(
            User.id.label("employee_id"),
            func.row_number()
            .over(
                order_by=(
                    func.avg(Attempt.score_percent).desc(),
                    func.count(Attempt.id).desc(),
                    func.max(Attempt.completed_at),
                    User.id,
                )
            )
            .label("position"),
        )
        .join(Attempt, Attempt.employee_id == User.id)
        .where(
            User.organization_id == organization_id,
            Attempt.status == "completed",
        )
        .group_by(User.id)
        .subquery()
    )
    ranking_result = await session.execute(
        select(ranking.c.position).where(ranking.c.employee_id == employee_id)
    )
    ranking_position = ranking_result.scalar_one_or_none()

    required_completion_percent = (
        int(completed_required / total_required * 100) if total_required else 0
    )
    progress = build_achievement_progress(
        completed_lessons=completed_lessons,
        perfect_lessons=perfect_lessons,
        average_score=average_score,
        completed_on_assignment_day=completed_on_assignment_day,
        required_completion_percent=required_completion_percent,
        ranking_position=ranking_position,
        longest_streak=_longest_consecutive_streak(completion_dates),
        completed_after_abandoning=completed_after_abandoning,
    )
    return {"employee_id": str(employee_id), **progress}
