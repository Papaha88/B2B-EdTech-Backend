"""Unit tests for fixes: leaderboard aggregation shape and config guards."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.api.dtos import LeaderboardEntry
from app.infrastructure.config import Settings


class TestLeaderboardEntry:
    def test_entry_includes_completed_lessons(self) -> None:
        entry = LeaderboardEntry(
            rank=1,
            employee_id="uuid",
            employee_name="Ann Lee",
            score_percent=95,
            completed_lessons=3,
            completed_at="2026-09-13T10:00:00+00:00",
        )
        assert entry.completed_lessons == 3
        assert entry.rank == 1


class TestProductionSecretGuard:
    def test_default_jwt_secret_rejected_in_production(self) -> None:
        with pytest.raises(ValidationError):
            Settings(environment="production", jwt_secret="dev-only-secret-change-me")

    def test_real_secret_accepted_in_production(self) -> None:
        settings = Settings(environment="production", jwt_secret="a-real-secret")
        assert settings.environment == "production"

    def test_default_secret_ok_in_local(self) -> None:
        settings = Settings(environment="local")
        assert settings.jwt_secret.get_secret_value() == "dev-only-secret-change-me"


class TestPublicBaseUrl:
    def test_activation_url_is_absolute(self) -> None:
        settings = Settings(environment="local")
        assert settings.public_base_url.startswith("http")
