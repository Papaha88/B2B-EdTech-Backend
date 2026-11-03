"""Assistant scenarios: the shared ``action_type`` contract (docs/AGENTS.md §21).

``ActionType`` is the single enum both the API and the frontend use to say
*what* the assistant is asked to do. Each scenario declares who may run it and
which request fields it needs; ``validate_request`` enforces that before any
stream is opened, so the client gets a 4xx instead of a stream error.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ActionType(StrEnum):
    # Admin
    AGENT = "agent"  # free-form agent with write tools (pre-existing behaviour)
    IMPROVE_TEXT = "improve_text"  # editor: rewrite a text block
    SHORTEN_TEXT = "shorten_text"  # editor: shorten a text block
    GENERATE_BLOCK = "generate_block"  # editor: new block by topic (see GeneratedBlockType)
    ANALYTICS_QA = "analytics_qa"  # answers over a text analytics summary
    # Any signed-in user (scoped to the user's own assignments)
    LESSON_QA = "lesson_qa"
    LESSON_SUMMARY = "lesson_summary"
    PRACTICE = "practice"
    RECOMMEND = "recommend"


class GeneratedBlockType(StrEnum):
    """Block types ``generate_block`` can produce (``block_type`` parameter)."""

    TEXT = "text"
    QUESTION_SINGLE = "question_single"  # one question, exactly four options
    DEFINITION_CARD = "definition_card"


ADMIN_ACTIONS = frozenset(
    {
        ActionType.AGENT,
        ActionType.IMPROVE_TEXT,
        ActionType.SHORTEN_TEXT,
        ActionType.GENERATE_BLOCK,
        ActionType.ANALYTICS_QA,
    }
)
EDITOR_ACTIONS = frozenset(
    {ActionType.IMPROVE_TEXT, ActionType.SHORTEN_TEXT, ActionType.GENERATE_BLOCK}
)
# Scenarios that may be continued by sending ``conversation_id`` again.
CONVERSATIONAL_ACTIONS = frozenset(
    {ActionType.LESSON_QA, ActionType.ANALYTICS_QA, ActionType.PRACTICE}
)
# Scenarios that accept file attachments (admin tooling only).
ATTACHMENT_ACTIONS = frozenset({ActionType.AGENT, ActionType.GENERATE_BLOCK})

SUMMARY_MIN_BULLETS = 5
SUMMARY_MAX_BULLETS = 7
PRACTICE_QUESTIONS = 3
QUIZ_OPTIONS = 4

MAX_PROMPT_CHARS = 10_000


@dataclass
class Exchange:
    """One finished question/answer pair of a conversation."""

    prompt: str
    answer: str
    # Lesson ids whose content the model saw for this answer; ``None`` = unknown (legacy).
    lessons: list[str] | None = None
    # How that answer was produced (``refused`` exchanges are not replayed).
    origin: str | None = None


@dataclass
class ScenarioContext:
    """Everything the preflight resolved about a request.

    Built once in ``prepare_scenario`` (request scope) and handed to the
    streaming generator, which re-reads content with its own DB sessions.
    """

    action_type: ActionType = ActionType.AGENT
    lesson_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    block_type: GeneratedBlockType | None = None
    conversation_id: uuid.UUID | None = None
    # Previous exchanges of the conversation, oldest first.
    history: list[Exchange] = field(default_factory=list)
    # State saved by the previous message of the conversation (practice).
    state: dict[str, Any] | None = None


class ScenarioRequestError(ValueError):
    """Request is missing a field the scenario needs (mapped to 422)."""

    def __init__(self, message: str, *, field: str, code: str) -> None:
        super().__init__(message)
        self.field = field
        self.code = code


def is_admin_only(action_type: ActionType) -> bool:
    return action_type in ADMIN_ACTIONS


def validate_request(
    *,
    action_type: ActionType,
    prompt: str | None,
    lesson_id: uuid.UUID | None,
    block_id: uuid.UUID | None,
    block_type: GeneratedBlockType | None,
    conversation_id: uuid.UUID | None,
) -> None:
    """Check that the fields a scenario needs are present (no DB access)."""

    def need(value: object, name: str) -> None:
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ScenarioRequestError(
                f"'{name}' is required for action_type '{action_type.value}'",
                field=name,
                code="REQUIRED_FIELD_MISSING",
            )

    if conversation_id is not None and action_type not in CONVERSATIONAL_ACTIONS:
        raise ScenarioRequestError(
            f"action_type '{action_type.value}' does not support conversation_id",
            field="conversation_id",
            code="CONVERSATION_NOT_SUPPORTED",
        )

    if action_type in {ActionType.AGENT, ActionType.LESSON_QA, ActionType.ANALYTICS_QA}:
        need(prompt, "prompt")
    elif action_type is ActionType.LESSON_SUMMARY:
        need(lesson_id, "lesson_id")
    elif action_type is ActionType.PRACTICE:
        if conversation_id is None:
            need(lesson_id, "lesson_id")  # start a new training
        else:
            need(prompt, "prompt")  # the employee's answer
    elif action_type in {ActionType.IMPROVE_TEXT, ActionType.SHORTEN_TEXT}:
        need(lesson_id, "lesson_id")
        need(block_id, "block_id")
    elif action_type is ActionType.GENERATE_BLOCK:
        need(lesson_id, "lesson_id")
        need(prompt, "prompt")
        need(block_type, "block_type")

    if block_type is not None and action_type is not ActionType.GENERATE_BLOCK:
        raise ScenarioRequestError(
            "'block_type' is only used by action_type 'generate_block'",
            field="block_type",
            code="UNEXPECTED_FIELD",
        )


# Machine-readable contract for the frontend (``GET /ai/scenarios``). Keep in
# sync with ``validate_request`` and docs/AGENTS.md §21.
SCENARIO_INFO: dict[ActionType, dict[str, Any]] = {
    ActionType.AGENT: {
        "audience": "admin", "required": ["prompt"], "optional": [],
        "attachments": True, "conversational": False,
    },
    ActionType.IMPROVE_TEXT: {
        "audience": "admin", "required": ["lesson_id", "block_id"], "optional": ["prompt"],
        "attachments": False, "conversational": False,
    },
    ActionType.SHORTEN_TEXT: {
        "audience": "admin", "required": ["lesson_id", "block_id"], "optional": ["prompt"],
        "attachments": False, "conversational": False,
    },
    ActionType.GENERATE_BLOCK: {
        "audience": "admin", "required": ["lesson_id", "prompt", "block_type"], "optional": [],
        "attachments": True, "conversational": False,
    },
    ActionType.ANALYTICS_QA: {
        "audience": "admin", "required": ["prompt"], "optional": ["conversation_id"],
        "attachments": False, "conversational": True,
    },
    ActionType.LESSON_QA: {
        "audience": "any", "required": ["prompt"], "optional": ["lesson_id", "conversation_id"],
        "attachments": False, "conversational": True,
    },
    ActionType.LESSON_SUMMARY: {
        "audience": "any", "required": ["lesson_id"], "optional": [],
        "attachments": False, "conversational": False,
    },
    ActionType.PRACTICE: {
        "audience": "any",
        "required": ["lesson_id (start) | conversation_id + prompt (answer)"],
        "optional": [], "attachments": False, "conversational": True,
    },
    ActionType.RECOMMEND: {
        "audience": "any", "required": [], "optional": ["prompt"],
        "attachments": False, "conversational": False,
    },
}
