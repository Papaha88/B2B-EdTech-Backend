from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest

from app.achievements.service import (
    _longest_consecutive_streak,
    build_achievement_progress,
    get_employee_achievements,
)
from app.api.dtos import EmployeeAchievementsResponse


def _achievement(progress: dict, achievement_id: str) -> dict:
    return next(
        item for item in progress["achievements"] if item["id"] == achievement_id
    )


def test_requested_achievement_thresholds_and_partial_progress() -> None:
    progress = build_achievement_progress(
        completed_lessons=10,
        perfect_lessons=5,
        average_score=89,
        longest_streak=6,
        completed_on_assignment_day=0,
        required_completion_percent=50,
        ranking_position=4,
    )

    first_lesson = _achievement(progress, "first_lesson")
    assert first_lesson["levels"][0]["achieved"] is True

    lesson_levels = _achievement(progress, "lesson_milestones")["levels"]
    assert [level["target"] for level in lesson_levels] == [5, 10, 25, 50, 75]
    assert [level["achieved"] for level in lesson_levels] == [
        True,
        True,
        False,
        False,
        False,
    ]

    streak_levels = _achievement(progress, "learning_streak")["levels"]
    assert [level["target"] for level in streak_levels] == [3, 7, 30]
    assert [level["achieved"] for level in streak_levels] == [True, False, False]
    assert streak_levels[1]["progress_percent"] == 85

    perfect_levels = _achievement(progress, "perfect_lessons")["levels"]
    assert [level["target"] for level in perfect_levels] == [5, 20]
    assert [level["achieved"] for level in perfect_levels] == [True, False]
    assert _achievement(progress, "average_score_90")["levels"][0]["achieved"] is False
    assert _achievement(progress, "organization_top_three")["levels"][0][
        "achieved"
    ] is False


def test_achievements_are_awarded_at_thresholds_and_rank_is_visible() -> None:
    progress = build_achievement_progress(
        completed_lessons=75,
        perfect_lessons=20,
        average_score=90,
        longest_streak=30,
        completed_on_assignment_day=1,
        required_completion_percent=100,
        ranking_position=1,
        completed_after_abandoning=1,
    )

    assert progress["earned_levels"] == progress["total_levels"]
    assert progress["total_levels"] == 17
    assert _achievement(progress, "organization_top_three")["current_rank"] == 1
    assert _achievement(progress, "organization_number_one")["levels"][0][
        "achieved"
    ]
    assert _achievement(progress, "comeback")["levels"][0]["achieved"]


def test_employees_without_a_leaderboard_rank_do_not_earn_ranking_badges() -> None:
    progress = build_achievement_progress(
        completed_lessons=0,
        perfect_lessons=0,
        average_score=None,
        ranking_position=None,
    )

    assert not _achievement(progress, "organization_top_three")["levels"][0][
        "achieved"
    ]
    assert not _achievement(progress, "organization_number_one")["levels"][0][
        "achieved"
    ]
    assert _achievement(progress, "organization_top_three")["current_rank"] is None


def test_longest_streak_uses_distinct_consecutive_calendar_days() -> None:
    assert _longest_consecutive_streak(
        [
            date(2026, 10, 1),
            date(2026, 10, 2),
            date(2026, 10, 2),
            date(2026, 10, 3),
            date(2026, 10, 6),
            date(2026, 10, 7),
        ]
    ) == 3
    assert _longest_consecutive_streak([]) == 0


@pytest.mark.asyncio
async def test_employee_achievements_returns_valid_response() -> None:
    session = AsyncMock()
    aggregate_result = Mock()
    aggregate_result.one.return_value = (4, 2, 90.0, 1, 2, 3, 1)
    dates_result = Mock()
    dates_result.scalars.return_value = [date(2026, 10, 1), date(2026, 10, 2)]
    ranking_result = Mock()
    ranking_result.scalar_one_or_none.return_value = 2
    session.execute.side_effect = [
        aggregate_result,
        dates_result,
        ranking_result,
    ]
    organization_id = uuid.uuid4()
    employee_id = uuid.uuid4()

    data = await get_employee_achievements(
        session,
        organization_id=organization_id,
        employee_id=employee_id,
    )

    response = EmployeeAchievementsResponse(**data)
    assert response.employee_id == employee_id
    assert len(response.achievements) == 10
    assert _achievement(data, "organization_top_three")["current_rank"] == 2
    assert session.execute.await_count == 3

    aggregate_sql = str(session.execute.await_args_list[0].args[0])
    assert "assignments.organization_id" in aggregate_sql
    assert "assignments.employee_id" in aggregate_sql
