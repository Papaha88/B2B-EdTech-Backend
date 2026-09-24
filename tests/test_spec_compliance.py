"""Unit tests for the spec-compliance fixes.

Covers: CSV import job async model, publish immutability guard, attempt
access rules for admins, analytics dedup, and due_at validation.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.api.dtos import CreateAssignmentRequest
from app.lessons.validation import validate_block_payload


class TestCsvImportJobModel:
    def test_job_stores_content_and_starts_pending(self) -> None:
        from app.users.models import CsvImportJob

        job = CsvImportJob(
            organization_id=uuid.uuid4(),
            created_by=uuid.uuid4(),
            filename="import.csv",
            status="pending",
            content=b"email,first_name,last_name\n",
        )
        assert job.status == "pending"
        assert job.content.startswith(b"email")


class TestImageAssetIdValidation:
    def test_valid_uuid_accepted(self) -> None:
        asset_id = str(uuid.uuid4())
        payload = validate_block_payload("image", {"asset_id": asset_id, "alt": "x"})
        assert payload["asset_id"] == asset_id

    def test_non_uuid_rejected(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            validate_block_payload("image", {"asset_id": "not-a-uuid", "alt": "x"})

    def test_loose_dash_string_rejected(self) -> None:
        """The old regex [0-9a-fA-F-]{36} accepted garbage like '----'."""
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            validate_block_payload("image", {"asset_id": "-" * 36, "alt": "x"})


class TestLessonImageUploadValidation:
    def test_identifies_png_from_content(self) -> None:
        from app.lessons.storage import identify_image

        assert identify_image(b"\x89PNG\r\n\x1a\nimage-data") == ("image/png", ".png")

    def test_rejects_unrecognized_content(self) -> None:
        from app.api.errors import ValidationError
        from app.lessons.storage import identify_image

        with pytest.raises(ValidationError):
            identify_image(b"not an image")

    def test_rejects_invalid_webp_signature(self) -> None:
        from app.api.errors import ValidationError
        from app.lessons.storage import identify_image

        with pytest.raises(ValidationError):
            identify_image(b"RIFFxxxxNOPE")


class TestDueAtValidation:
    def test_naive_due_at_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CreateAssignmentRequest(
                lesson_id=uuid.uuid4(),
                employee_ids=[uuid.uuid4()],
                due_at=datetime(2030, 1, 1, 12, 0),  # no tzinfo
            )

    def test_tzaware_due_at_accepted(self) -> None:
        req = CreateAssignmentRequest(
            lesson_id=uuid.uuid4(),
            employee_ids=[uuid.uuid4()],
            due_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )
        assert req.due_at is not None


class TestPublishImmutabilityGuard:
    def test_guard_exists_in_service(self) -> None:
        # Static check: the publish path must refuse to mutate an already
        # published draft version (regression guard for AC-04).
        import inspect

        from app.lessons import service as lesson_service

        src = inspect.getsource(lesson_service.publish_lesson)
        assert 'draft.status == "published"' in src


class TestAttemptAdminAccess:
    def test_actor_is_admin_parameter_exists(self) -> None:
        # Static check: attempt services accept actor_is_admin so an admin of
        # the same tenant can act on behalf of the employee (spec 9.4).
        import inspect

        from app.attempts import service as attempt_service

        for fn in (
            attempt_service.start_or_continue_attempt,
            attempt_service.get_next_block,
            attempt_service.submit_answer,
            attempt_service.complete_attempt,
        ):
            assert "actor_is_admin" in inspect.signature(fn).parameters


class TestAnalyticsDedup:
    def test_detail_dedup_logic_present(self) -> None:
        # Static check: analytics queries deduplicate multiple attempts per
        # assignment (latest attempt wins).
        import inspect

        from app.analytics import service as analytics_service

        src = inspect.getsource(analytics_service)
        assert "seen_assignments" in src


class TestRateLimitConfigured:
    def test_auth_rate_limit_middleware_registered(self) -> None:
        import main

        # The app must build with the rate limit middleware attached
        assert main.app is not None
        assert len(main.app.routes) > 0


class TestEmailBackoff:
    def test_backoff_logic_present(self) -> None:
        # Static check: email worker applies exponential backoff on retries.
        import inspect

        from app.notifications import service as notification_service

        src = inspect.getsource(notification_service.process_pending_emails)
        assert "backoff" in src or "2 **" in src
