"""Unit tests for lesson validation, security and scoring logic."""

from __future__ import annotations

import pytest

from app.api.errors import ValidationError
from app.auth.security import hash_password, verify_password
from app.lessons.validation import (
    estimate_duration,
    sanitize_mdx,
    strip_correct_answers,
    validate_block_payload,
    validate_video_url,
)


class TestPasswordSecurity:
    def test_hash_and_verify(self) -> None:
        hashed = hash_password("Passw0rd123")
        assert hashed != "Passw0rd123"
        assert verify_password("Passw0rd123", hashed)

    def test_wrong_password_fails(self) -> None:
        hashed = hash_password("Passw0rd123")
        assert not verify_password("wrong", hashed)

    def test_hashes_are_salted(self) -> None:
        assert hash_password("same") != hash_password("same")


class TestBlockValidation:
    def test_text_block_sanitized(self) -> None:
        payload = validate_block_payload(
            "text", {"content": "<p>ok</p><script>alert(1)</script>"}
        )
        assert "<script>" not in payload["content"]
        assert "ok" in payload["content"]

    def test_unknown_type_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_block_payload("hologram", {"content": "x"})

    def test_question_requires_correct_key(self) -> None:
        with pytest.raises(ValidationError):
            validate_block_payload(
                "question_single",
                {"prompt": "q?", "options": {"a": "1", "b": "2"}, "correct_option_key": "z"},
            )

    def test_question_needs_two_options(self) -> None:
        with pytest.raises(ValidationError):
            validate_block_payload(
                "question_single",
                {"prompt": "q?", "options": {"a": "1"}, "correct_option_key": "a"},
            )

    def test_valid_question(self) -> None:
        payload = validate_block_payload(
            "question_single",
            {"prompt": "q?", "options": {"a": "1", "b": "2"}, "correct_option_key": "a"},
        )
        assert payload["correct_option_key"] == "a"

    def test_definition_card_requires_both_fields(self) -> None:
        with pytest.raises(ValidationError):
            validate_block_payload("definition_card", {"term": "T"})

    def test_video_url_protocol_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_video_url("http://youtube.com/watch?v=1")

    def test_video_url_unknown_provider_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_video_url("https://evil.example.com/video")

    def test_video_url_valid(self) -> None:
        url = validate_video_url("https://youtube.com/watch?v=abc")
        assert url == "https://youtube.com/watch?v=abc"


class TestPlayerSafety:
    def test_correct_answer_stripped_for_player(self) -> None:
        payload = {
            "prompt": "q?",
            "options": {"a": "1", "b": "2"},
            "correct_option_key": "a",
        }
        safe = strip_correct_answers(payload, "question_single")
        assert "correct_option_key" not in safe
        assert "options" in safe

    def test_non_question_payload_untouched(self) -> None:
        payload = {"content": "text"}
        assert strip_correct_answers(payload, "text") == payload


class TestDurationEstimation:
    def test_deterministic(self) -> None:
        blocks = [
            {"type": "text", "payload": {"content": "x" * 150}},
            {"type": "question_single", "payload": {}},
        ]
        assert estimate_duration(blocks) == estimate_duration(blocks)

    def test_minimum_duration(self) -> None:
        assert estimate_duration([]) == 60


class TestSanitization:
    def test_script_tags_removed(self) -> None:
        cleaned = sanitize_mdx("hello <script>evil()</script> world")
        assert "script" not in cleaned
        assert "hello" in cleaned
