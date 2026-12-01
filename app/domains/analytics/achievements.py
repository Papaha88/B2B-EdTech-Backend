"""Achievements: metrics computed on the fly, level awards persisted by the in-app consumer."""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.events import emit_event
from app.db.base import AssignmentStatus, AttemptStatus
from app.db.models import AchievementAward, Assignment, Attempt
from app.domains.analytics.queries import leaderboard_rows

ROMAN = ["I", "II", "III", "IV", "V", "VI"]


@dataclass(frozen=True, slots=True)
class AchievementDef:
    id: str
    title: str
    description: str
    metric: str
    unit: str
    targets: tuple[int, ...]
    lower_is_better: bool = False

    def level_title(self, level: int) -> str:
        return self.title if len(self.targets) == 1 else f"{self.title} {ROMAN[level - 1]}"


CATALOG: tuple[AchievementDef, ...] = (
    AchievementDef(
        "first_lesson", "Первый урок", "Пройдите первый урок", "completed_lessons", "lessons", (1,)
    ),
    AchievementDef(
        "lesson_milestones",
        "На пути знаний",
        "Проходите уроки один за другим",
        "completed_lessons",
        "lessons",
        (5, 10, 25, 50, 75),
    ),
    AchievementDef(
        "learning_streak",
        "Учебный ритм",
        "Завершайте уроки несколько дней подряд",
        "longest_streak",
        "days",
        (3, 7, 30),
    ),
    AchievementDef(
        "perfect_lessons", "Безупречно", "Проходите уроки на 100%", "perfect_lessons", "lessons", (5, 20)
    ),
    AchievementDef(
        "average_score_90",
        "Стабильное мастерство",
        "Держите средний балл от 90%",
        "average_score",
        "percent",
        (90,),
    ),
    AchievementDef(
        "same_day_completion",
        "Сразу в дело",
        "Пройдите урок в день назначения",
        "completed_on_assignment_day",
        "lessons",
        (1,),
    ),
    AchievementDef(
        "all_required_assignments",
        "На все сто",
        "Завершите все обязательные назначения",
        "required_completion_percent",
        "percent",
        (100,),
    ),
    AchievementDef(
        "organization_top_three",
        "В тройке лидеров",
        "Войдите в топ-3 рейтинга организации",
        "ranking_position",
        "place",
        (3,),
        lower_is_better=True,
    ),
    AchievementDef(
        "organization_number_one",
        "Лидер организации",
        "Займите первое место в рейтинге",
        "ranking_position",
        "place",
        (1,),
        lower_is_better=True,
    ),
    AchievementDef(
        "comeback",
        "Сила возвращения",
        "Завершите урок после брошенной попытки",
        "completed_after_abandoning",
        "lessons",
        (1,),
    ),
)


def _longest_streak(days: list[date]) -> int:
    best = current = 0
    previous: date | None = None
    for day in sorted(set(days)):
        current = current + 1 if previous is not None and day - previous == timedelta(days=1) else 1
        best = max(best, current)
        previous = day
    return best


async def compute_metrics(
    session: AsyncSession, organization_id: uuid.UUID, employee_id: uuid.UUID
) -> dict[str, Any]:
    base = and_(Assignment.organization_id == organization_id, Assignment.employee_id == employee_id)
    completed_lessons = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .where(base, Assignment.status == AssignmentStatus.completed)
    )
    completed_attempts = (
        select(Attempt.assignment_id, Attempt.score_percent, Attempt.completed_at, Assignment.created_at)
        .join(Assignment, Assignment.id == Attempt.assignment_id)
        .where(base, Attempt.status == AttemptStatus.completed)
    )
    rows = (await session.execute(completed_attempts)).all()
    perfect = sum(1 for r in rows if r.score_percent == 100)
    scores = [r.score_percent for r in rows if r.score_percent is not None]
    average_score = round(sum(scores) / len(scores), 1) if scores else 0
    same_day = sum(1 for r in rows if r.completed_at and _utc_day(r.completed_at) == _utc_day(r.created_at))
    streak = _longest_streak([_utc_day(r.completed_at) for r in rows if r.completed_at])
    required_total = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .where(base, Assignment.is_required.is_(True), Assignment.status != AssignmentStatus.revoked)
    )
    required_done = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .where(base, Assignment.is_required.is_(True), Assignment.status == AssignmentStatus.completed)
    )
    required_percent = round((required_done or 0) / required_total * 100) if required_total else 0
    comeback = await session.scalar(
        select(func.count())
        .select_from(Assignment)
        .where(
            base,
            Assignment.status == AssignmentStatus.completed,
            exists().where(Attempt.assignment_id == Assignment.id, Attempt.status == AttemptStatus.abandoned),
        )
    )
    ranking = next(
        (
            r["rank"]
            for r in await leaderboard_rows(session, organization_id)
            if r["employee_id"] == employee_id
        ),
        None,
    )
    return {
        "completed_lessons": completed_lessons or 0,
        "perfect_lessons": perfect,
        "average_score": average_score,
        "completed_on_assignment_day": same_day,
        "required_completion_percent": required_percent,
        "ranking_position": ranking,
        "longest_streak": streak,
        "completed_after_abandoning": comeback or 0,
    }


def _utc_day(value: Any) -> date:
    return value.astimezone(UTC).date()


def _level(defn: AchievementDef, value: Any, target: int) -> tuple[bool, float]:
    if defn.lower_is_better:
        if value is None:
            return False, 0
        achieved = value <= target
        return achieved, 100 if achieved else min(99, round(target / value * 100, 1))
    achieved = (value or 0) >= target
    return achieved, 100 if achieved else min(99, round((value or 0) / target * 100, 1))


def build_progress(employee_id: uuid.UUID, metrics: dict[str, Any]) -> dict[str, Any]:
    achievements = []
    earned_total = 0
    total_levels = 0
    for defn in CATALOG:
        value = metrics.get(defn.metric)
        levels = []
        earned = 0
        for index, target in enumerate(defn.targets, start=1):
            achieved, percent = _level(defn, value, target)
            earned += achieved
            levels.append(
                {
                    "level": index,
                    "title": defn.level_title(index),
                    "target": target,
                    "progress": value if value is not None else 0,
                    "progress_percent": percent,
                    "achieved": achieved,
                }
            )
        earned_total += earned
        total_levels += len(defn.targets)
        next_level = next((lvl["level"] for lvl in levels if not lvl["achieved"]), None)
        achievements.append(
            {
                "id": defn.id,
                "title": defn.title,
                "description": defn.description,
                "current_value": value if value is not None else 0,
                "current_rank": value if defn.metric == "ranking_position" else None,
                "unit": defn.unit,
                "earned_levels": earned,
                "current_level": max((lvl["level"] for lvl in levels if lvl["achieved"]), default=0),
                "next_level": next_level,
                "levels": levels,
            }
        )
    return {
        "employee_id": employee_id,
        "earned_levels": earned_total,
        "total_levels": total_levels,
        "achievements": achievements,
    }


async def award_achievements(
    session: AsyncSession, organization_id: uuid.UUID, employee_id: uuid.UUID
) -> list[tuple[AchievementDef, int]]:
    """Insert newly reached levels (idempotent via deterministic uuid5 + ON CONFLICT DO NOTHING)."""
    metrics = await compute_metrics(session, organization_id, employee_id)
    awarded: list[tuple[AchievementDef, int]] = []
    for defn in CATALOG:
        value = metrics.get(defn.metric)
        for level, target in enumerate(defn.targets, start=1):
            achieved, _ = _level(defn, value, target)
            if not achieved:
                continue
            award_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{organization_id}:{employee_id}:{defn.id}:{level}")
            inserted = await session.scalar(
                insert(AchievementAward)
                .values(
                    id=award_id,
                    organization_id=organization_id,
                    employee_id=employee_id,
                    achievement_id=defn.id,
                    level=level,
                )
                .on_conflict_do_nothing()
                .returning(AchievementAward.id)
            )
            if inserted is None:
                continue
            awarded.append((defn, level))
            record_action(
                session,
                organization_id=organization_id,
                actor_id=None,
                action="achievement.earned",
                target_type="user",
                target_id=employee_id,
                actor_type="system",
                metadata={"achievement_id": defn.id, "level": level},
            )
            emit_event(
                session,
                "achievement.earned",
                aggregate_type="user",
                aggregate_id=employee_id,
                organization_id=organization_id,
                payload={
                    "employee_id": employee_id,
                    "achievement_id": defn.id,
                    "level": level,
                    "level_title": defn.level_title(level),
                },
            )
    return awarded
