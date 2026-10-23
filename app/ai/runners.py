"""Runners for the single-purpose scenarios (everything except the tool loop).

Each runner is an async generator yielding SSE events. It reports its outcome
by mutating the ``RunState`` it receives (final text, structured result, state
for the next message); ``agent.run_agent_streaming`` owns the session
lifecycle around it.
"""

from __future__ import annotations

import random
import string
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

from app.ai import prompts
from app.ai.attachments import build_user_content
from app.ai.editor import create_proposal, load_editor_input
from app.ai.learner import (
    AssignedLesson,
    get_assigned_lesson,
    html_to_text,
    lesson_version_text,
    list_assigned_lessons,
    rank_recommendations,
)
from app.ai.runtime import RunState, ScenarioError, ask_json, sse, stream_reply
from app.ai.scenarios import (
    PRACTICE_QUESTIONS,
    QUIZ_OPTIONS,
    SUMMARY_MAX_BULLETS,
    SUMMARY_MIN_BULLETS,
    ActionType,
    GeneratedBlockType,
)
from app.api.errors import ValidationError
from app.infrastructure.db.engine import get_session_factory
from app.lessons.validation import validate_block_payload

RECOMMENDATIONS_LIMIT = 3
DEFAULT_RECOMMEND_PROMPT = "Что мне поучить дальше?"

Events = AsyncGenerator[dict[str, str], None]


async def assigned_lesson_with_text(
    run: RunState, lesson_id: uuid.UUID, *, version_id: uuid.UUID | None = None
) -> tuple[AssignedLesson, str]:
    """The employee's assigned lesson and its readable text (pinned version)."""
    factory = get_session_factory()
    async with factory() as session:
        assigned = await get_assigned_lesson(
            session,
            organization_id=run.organization_id,
            employee_id=run.actor_id,
            lesson_id=lesson_id,
        )
        if assigned is None:
            raise ScenarioError("Lesson is not available")
        text = await lesson_version_text(
            session,
            version_id=version_id or assigned.version_id,
            max_chars=run.settings.ai_lesson_context_max_chars,
        )
    return assigned, text


def _data_block(tag: str, text: str, **attrs: str) -> str:
    attr_text = "".join(f' {k}="{v.replace(chr(34), chr(39))}"' for k, v in attrs.items())
    return f"<{tag}{attr_text}>\n{text}\n</{tag}>"


# --- Summary ---------------------------------------------------------------


def _clean_bullet(raw: Any) -> str:
    text = str(raw).strip()
    return text.lstrip("-•*–— \t").lstrip("0123456789").lstrip(".) ").strip()


def validate_bullets(data: Any) -> list[str]:
    """5-7 non-empty bullets; surplus bullets beyond 7 are dropped."""
    raw = data.get("bullets") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ValueError('expected {"bullets": [...]}')
    bullets = [b for b in (_clean_bullet(x) for x in raw) if b]
    if len(bullets) < SUMMARY_MIN_BULLETS:
        raise ValueError(f"need at least {SUMMARY_MIN_BULLETS} bullets, got {len(bullets)}")
    return bullets[:SUMMARY_MAX_BULLETS]


async def run_summary(run: RunState) -> Events:
    assigned, text = await assigned_lesson_with_text(run, run.ctx.lesson_id)
    if not text:
        run.final_summary = prompts.MSG_NO_LESSON_TEXT
        run.result = {"lesson_id": str(assigned.lesson_id), "title": assigned.title, "bullets": []}
        yield sse("thinking", {"text": run.final_summary})
        return

    messages = [
        {"role": "system", "content": prompts.SUMMARY},
        {"role": "user", "content": _data_block("lesson", text, title=assigned.title)},
    ]
    bullets = await ask_json(run, messages, validate_bullets)
    run.final_summary = "**TL;DR**\n\n" + "\n".join(f"- {b}" for b in bullets)
    run.result = {"lesson_id": str(assigned.lesson_id), "title": assigned.title, "bullets": bullets}
    yield sse("thinking", {"text": run.final_summary})


# --- Practice --------------------------------------------------------------


def validate_questions(data: Any) -> list[str]:
    raw = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ValueError('expected {"questions": [...]}')
    questions = [str(q).strip() for q in raw if str(q).strip()]
    if len(questions) < PRACTICE_QUESTIONS:
        raise ValueError(f"need {PRACTICE_QUESTIONS} questions, got {len(questions)}")
    return questions[:PRACTICE_QUESTIONS]


def _question_message(index: int, total: int, question: str) -> str:
    return f"Вопрос {index + 1} из {total}: {question}"


def _practice_result(state: dict[str, Any]) -> dict[str, Any]:
    total = len(state["questions"])
    finished = state["finished"]
    return {
        "total": total,
        "answered": state["current"],
        "finished": finished,
        "step": None if finished else state["current"] + 1,
        "question": None if finished else state["questions"][state["current"]],
    }


async def run_practice(run: RunState) -> Events:
    state = run.ctx.state
    if state is None:
        async for event in _practice_start(run):
            yield event
    else:
        async for event in _practice_answer(run, state):
            yield event


async def _practice_start(run: RunState) -> Events:
    assigned, text = await assigned_lesson_with_text(run, run.ctx.lesson_id)
    if not text:
        run.final_summary = prompts.MSG_NO_LESSON_TEXT
        yield sse("thinking", {"text": run.final_summary})
        return

    messages = [
        {"role": "system", "content": prompts.PRACTICE_QUESTIONS_SYSTEM},
        {"role": "user", "content": _data_block("lesson", text, title=assigned.title)},
    ]
    questions = await ask_json(run, messages, validate_questions)
    state = {
        "lesson_id": str(assigned.lesson_id),
        "version_id": str(assigned.version_id),
        "questions": questions,
        "current": 0,
        "finished": False,
    }
    intro = f"Проверим, как вы усвоили урок «{assigned.title}». Отвечайте своими словами.\n\n"
    run.final_summary = intro + _question_message(0, len(questions), questions[0])
    run.new_state = state
    run.result = _practice_result(state)
    yield sse("thinking", {"text": run.final_summary})


async def _practice_answer(run: RunState, state: dict[str, Any]) -> Events:
    current = state["current"]
    questions = state["questions"]
    _assigned, text = await assigned_lesson_with_text(
        run, uuid.UUID(state["lesson_id"]), version_id=uuid.UUID(state["version_id"])
    )
    messages = [
        {"role": "system", "content": prompts.PRACTICE_FEEDBACK},
        {
            "role": "user",
            "content": "\n\n".join(
                [
                    _data_block("lesson", text),
                    _data_block("question", questions[current]),
                    _data_block("employee_answer", run.prompt),
                ]
            ),
        },
    ]
    async for event in stream_reply(run, messages):
        yield event
    comment = run.extras["reply"].strip()
    if not comment:
        raise ScenarioError("The model returned an empty comment")

    nxt = current + 1
    finished = nxt >= len(questions)
    tail = (
        prompts.MSG_PRACTICE_DONE
        if finished
        else _question_message(nxt, len(questions), questions[nxt])
    )
    yield sse("thinking", {"text": "\n\n" + tail})
    run.final_summary = f"{comment}\n\n{tail}"
    run.new_state = {**state, "current": nxt, "finished": finished}
    run.result = _practice_result(run.new_state)


# --- Recommendations -------------------------------------------------------


async def run_recommend(run: RunState) -> Events:
    now = datetime.now(timezone.utc)
    factory = get_session_factory()
    async with factory() as session:
        open_items = await list_assigned_lessons(
            session,
            organization_id=run.organization_id,
            employee_id=run.actor_id,
            open_only=True,
        )
    ranked = rank_recommendations(open_items, now=now, limit=RECOMMENDATIONS_LIMIT)
    run.result = {
        "unfinished_total": len(open_items),
        "recommendations": [
            {"rank": i, **item.as_dict(now)} for i, item in enumerate(ranked, start=1)
        ],
    }
    if not ranked:
        run.final_summary = prompts.MSG_NO_OPEN_ASSIGNMENTS
        yield sse("thinking", {"text": run.final_summary})
        return

    # The model only phrases the reasons; the lessons themselves are server-chosen.
    listing = "\n".join(
        f"{r['rank']}. \"{r['title']}\" — status: {r['status']}, progress: "
        f"{r['progress_percent']}%, required: {r['is_required']}, "
        f"deadline: {r['due_at'] or 'none'}, overdue: {r['overdue']}"
        for r in run.result["recommendations"]
    )
    messages = [
        {"role": "system", "content": prompts.RECOMMEND},
        {"role": "user", "content": f"{run.prompt or DEFAULT_RECOMMEND_PROMPT}\n\n{listing}"},
    ]
    async for event in stream_reply(run, messages):
        yield event
    run.final_summary = run.extras["reply"].strip()


# --- Editor ----------------------------------------------------------------


def _validated(block_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_block_payload(block_type, payload)
    except ValidationError as exc:
        raise ValueError(exc.detail if hasattr(exc, "detail") else str(exc)) from exc


def _text_validator(old_text: str | None, *, shorter: bool):
    def validate(data: Any) -> dict[str, Any]:
        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ValueError('expected {"content": "<html>"}')
        payload = _validated("text", {"content": content})
        if shorter and old_text is not None and len(html_to_text(payload["content"])) >= len(
            html_to_text(old_text)
        ):
            raise ValueError("the result is not shorter than the original")
        return payload

    return validate


def _definition_validator(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError('expected {"term": "...", "definition": "..."}')
    return _validated(
        "definition_card",
        {"term": str(data.get("term", "")), "definition": str(data.get("definition", ""))},
    )


def _question_validator(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    options = data.get("options")
    index = data.get("correct_index")
    if (
        not isinstance(options, list)
        or len(options) != QUIZ_OPTIONS
        or not all(isinstance(o, str) and o.strip() for o in options)
        or len({o.strip().lower() for o in options}) != QUIZ_OPTIONS
    ):
        raise ValueError(f"need exactly {QUIZ_OPTIONS} distinct non-empty options")
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < QUIZ_OPTIONS:
        raise ValueError(f"correct_index must be an integer 0-{QUIZ_OPTIONS - 1}")
    # Models like putting the right answer first: shuffle, tracking the key.
    order = list(range(QUIZ_OPTIONS))
    random.shuffle(order)
    keys = string.ascii_lowercase[:QUIZ_OPTIONS]
    return _validated(
        "question_single",
        {
            "prompt": str(data.get("prompt", "")),
            "options": {keys[pos]: options[src].strip() for pos, src in enumerate(order)},
            "correct_option_key": keys[order.index(index)],
        },
    )


_GENERATORS = {
    GeneratedBlockType.TEXT: (prompts.EDITOR_TEXT, None),
    GeneratedBlockType.DEFINITION_CARD: (prompts.EDITOR_DEFINITION, _definition_validator),
    GeneratedBlockType.QUESTION_SINGLE: (prompts.EDITOR_QUESTION, _question_validator),
}


async def run_editor(run: RunState) -> Events:
    ctx = run.ctx
    factory = get_session_factory()
    async with factory() as session:
        inp = await load_editor_input(
            session,
            organization_id=run.organization_id,
            lesson_id=ctx.lesson_id,
            block_id=ctx.block_id,
        )

    instruction = run.prompt.strip() or "-"
    header = f'Lesson: "{inp.lesson_title}"'
    if inp.lesson_description:
        header += f"\nDescription: {inp.lesson_description}"

    before: dict[str, Any] | None = None
    if ctx.action_type in (ActionType.IMPROVE_TEXT, ActionType.SHORTEN_TEXT):
        shorten = ctx.action_type is ActionType.SHORTEN_TEXT
        old = inp.block_payload["content"]
        system = prompts.EDITOR_SHORTEN if shorten else prompts.EDITOR_IMPROVE
        user = (
            f"{header}\nAuthor instruction: {instruction}\n\n"
            + _data_block("text_block", old)
        )
        validator = _text_validator(old, shorter=shorten)
        block_type, operation, before = "text", "replace_block", inp.block_payload
        user_content: Any = user
    else:
        block_type = ctx.block_type.value
        system, validator = _GENERATORS[ctx.block_type]
        validator = validator or _text_validator(None, shorter=False)
        outline = "\n".join(f"- {line}" for line in inp.outline) or "- (empty lesson)"
        user_content = build_user_content(
            f"{header}\nExisting blocks:\n{outline}\n\nTopic from the author: {instruction}",
            run.attachments,
        )
        operation = "add_block"

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]
    payload = await ask_json(run, messages, validator)

    proposal = await create_proposal(
        organization_id=run.organization_id,
        actor_id=run.actor_id,
        session_id=run.session_id,
        lesson_id=ctx.lesson_id,
        action_type=ctx.action_type.value,
        operation=operation,
        block_type=block_type,
        payload=payload,
        block_id=ctx.block_id,
        before=before,
    )
    run.result = {"proposal": proposal}
    run.final_summary = prompts.MSG_PROPOSAL_READY
    yield sse("proposal", proposal)
