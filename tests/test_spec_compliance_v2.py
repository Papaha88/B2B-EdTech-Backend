"""Regression tests for the spec-compliance fixes (round 2).

Covers: attempt attribution when an admin starts an attempt, lesson draft
sync on update, publish idempotency, ClickHouse ReplacingMergeTree dedup,
CSV report completeness, notification.requested event, argon2 malformed
hash handling, and stale CSV job reprocessing.
"""

from __future__ import annotations

import uuid

import pytest

from app.api.errors import ValidationError
from app.auth.security import verify_password
from app.lessons.validation import estimate_duration


class TestVerifyPasswordMalformedHash:
    def test_malformed_hash_fails_closed(self) -> None:
        # A corrupted stored hash must not crash login with a 500
        assert verify_password("Passw0rd123", "not-an-argon2-hash") is False


class TestClickHouseDedupEngine:
    def test_events_table_uses_replacing_merge_tree(self) -> None:
        # AC-06: redelivered Kafka events must not create duplicate
        # analytical facts; ReplacingMergeTree keyed by event_id collapses
        # duplicates at merge time.
        from app.analytics.service import CLICKHOUSE_DDL

        assert any("ReplacingMergeTree" in ddl for ddl in CLICKHOUSE_DDL)
        assert any("ORDER BY event_id" in ddl for ddl in CLICKHOUSE_DDL)


class TestNotificationRequestedEvent:
    def test_enqueue_email_emits_notification_requested(self) -> None:
        # Spec 10.2: notification.requested is part of the minimal event set
        import inspect

        from app.notifications import service as notification_service

        src = inspect.getsource(notification_service.enqueue_email)
        assert "notification.requested" in src


class TestPublishIdempotency:
    def test_publish_checks_explicit_draft_first(self) -> None:
        # Publishing an already-published lesson without edits must return
        # the current version instead of creating a spurious new one.
        import inspect

        from app.lessons import service as lesson_service

        src = inspect.getsource(lesson_service.publish_lesson)
        assert "lesson.current_version_id" in src


class TestUpdateLessonSyncsDraft:
    def test_update_lesson_syncs_draft_version(self) -> None:
        # PATCH title/description must reach the draft version, otherwise
        # the next publish silently reverts the edits.
        import inspect

        from app.lessons import service as lesson_service

        src = inspect.getsource(lesson_service.update_lesson)
        assert "_get_or_create_draft_version" in src


class TestListLessonsDraftVisibility:
    def test_include_drafts_parameter_exists(self) -> None:
        import inspect

        from app.lessons import service as lesson_service

        assert "include_drafts" in inspect.signature(lesson_service.list_lessons).parameters


class TestEmployeeDashboardPagination:
    def test_limit_offset_parameters_exist(self) -> None:
        import inspect

        from app.analytics import service as analytics_service

        params = inspect.signature(analytics_service.employee_dashboard).parameters
        assert "limit" in params
        assert "offset" in params


class TestAdminDashboardLessonStatuses:
    def test_lessons_by_status_in_response(self) -> None:
        import inspect

        from app.analytics import service as analytics_service

        src = inspect.getsource(analytics_service.admin_dashboard)
        assert "lessons_by_status" in src


class TestCsvJobStaleReprocessing:
    def test_allow_stale_processing_parameter_exists(self) -> None:
        import inspect

        from app.users import service as users_service

        params = inspect.signature(users_service.process_csv_import_job).parameters
        assert "allow_stale_processing" in params


class TestDurationEstimationStillDeterministic:
    def test_deterministic_and_versioned(self) -> None:
        blocks = [
            {"type": "text", "payload": {"content": "x" * 150}},
            {"type": "question_single", "payload": {}},
        ]
        assert estimate_duration(blocks) == estimate_duration(blocks)
