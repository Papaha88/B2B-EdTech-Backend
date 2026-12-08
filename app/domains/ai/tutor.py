"""Tutor mode: while the user takes a lesson, the agent guides instead of revealing test answers."""

import json
import re

from app.domains.ai.tools import API_PREFIX
from app.domains.lessons.blocks import ANSWER_KEYS, strip_answer_keys

LESSON_PLAYER = "lesson_player"
TAKING_TEST = re.compile(rf"^{re.escape(API_PREFIX)}/attempts/[^/]+/(answers|complete)$")
BLOCKED_DETAIL = (
    "The user is taking this lesson: the agent must not answer test questions or complete the attempt "
    "for them. Help them reason about the question instead."
)


def is_active(page_context: dict[str, object] | None) -> bool:
    return bool(page_context) and page_context.get("kind") == LESSON_PLAYER


def is_forbidden(method: str, path: str) -> bool:
    return method.upper() == "POST" and TAKING_TEST.match(path.rstrip("/")) is not None


def blocked_result() -> str:
    return json.dumps({"error": BLOCKED_DETAIL, "status": "blocked_in_lesson"}, ensure_ascii=False)


def redact(value: object) -> object:
    """Drop answer keys of question blocks at any depth of an API response."""
    if isinstance(value, dict):
        cleaned = strip_answer_keys(value) if ANSWER_KEYS.intersection(value) else value
        return {key: redact(item) for key, item in cleaned.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value
