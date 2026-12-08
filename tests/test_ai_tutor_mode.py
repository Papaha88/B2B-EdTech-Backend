import json
from typing import Any

import pytest
from litestar.testing import AsyncTestClient

from tests.conftest import SAMPLE_BLOCKS, Org, register
from tests.test_ai_agent import ScriptedLLM, api, run_agent, say, send, start_conversation, tools
from tests.test_ai_assistant import assign

ANSWER_KEY_FIELDS = ("correct_option_key", "correct_option_keys", "correct_pairs")

QUIZ_BLOCKS: list[dict[str, Any]] = [
    {
        "type": "question_single",
        "payload": {
            "prompt": "Что защищает голову?",
            "options": {"a": "Перчатки", "b": "Каска"},
            "correct_option_key": "b",
        },
    },
    {"type": "text", "payload": {"content": "<p>Каска обязательна на складе.</p>"}},
]


def player(lesson_id: str) -> dict[str, Any]:
    return {"kind": "lesson_player", "lesson_id": lesson_id}


def new_tool_contents(llm: ScriptedLLM) -> list[str]:
    """Tool results produced in the current run: everything after the last user message."""
    messages = llm.requests[-1]["messages"]
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    return [m["content"] for m in messages[last_user + 1 :] if m["role"] == "tool"]


def leaked_keys(content: str) -> list[str]:
    return [field for field in ANSWER_KEY_FIELDS if field in content]


async def author(client: AsyncTestClient[Any], org: Org, who: str) -> tuple[dict[str, str], str]:
    """Returns (auth headers, lesson id) of an admin or a methodist who owns a lesson with every key type."""
    if who == "admin":
        lesson = await org.published_lesson()
        return org.h, lesson["id"]
    user, mh = await org.employee("methodist@example.com")
    granted = await client.post(
        f"/api/v1/employees/{user['id']}/roles",
        json={"role_code": "methodist", "permissions": []},
        headers=org.h,
    )
    assert granted.status_code in (200, 201), granted.text
    lesson = (await client.post("/api/v1/lessons", json={"title": "Методичка"}, headers=mh)).json()
    for block in SAMPLE_BLOCKS:
        r = await client.post(f"/api/v1/lessons/{lesson['id']}/blocks", json=block, headers=mh)
        assert r.status_code == 201, r.text
    return mh, lesson["id"]


async def read_version(
    client: AsyncTestClient[Any],
    app: Any,
    h: dict[str, str],
    conversation_id: str,
    lesson_id: str,
    **body: Any,
) -> str:
    """Ask the agent to read version 1 of the lesson; returns the tool result the model saw."""
    posted = await send(client, h, conversation_id, "Какой правильный ответ в вопросе 2+2?", **body)
    assert posted.status_code == 202, posted.text
    llm = ScriptedLLM(tools(api("GET", f"/lessons/{lesson_id}/versions/1")), say("Подумайте сами"))
    await run_agent(app, llm)
    contents = new_tool_contents(llm)
    assert len(contents) == 1
    return contents[0]


@pytest.mark.parametrize("who", ["admin", "methodist"])
async def test_lesson_player_hides_answer_keys_from_the_agent_for_any_role(
    client: AsyncTestClient[Any], app: Any, who: str
) -> None:
    org = await register(client)
    h, lesson_id = await author(client, org, who)
    assert leaked_keys(
        json.dumps((await client.get(f"/api/v1/lessons/{lesson_id}/versions/1", headers=h)).json())
    ) == list(ANSWER_KEY_FIELDS)  # the author's own API still returns keys

    conv = await start_conversation(client, h)
    seen = await read_version(client, app, h, conv["id"], lesson_id, page_context=player(lesson_id))
    assert json.loads(seen)["status"] == 200
    assert "2+2?" in seen and "Even numbers" in seen  # lesson material stays available for hints
    assert leaked_keys(seen) == []


@pytest.mark.parametrize(
    "page_context",
    [
        pytest.param(None, id="no-page-context"),
        pytest.param({"kind": "lesson_editor", "lesson_id": "LESSON"}, id="lesson-editor"),
        pytest.param({"kind": "knowledge_base_document", "lesson_id": None}, id="other-page"),
    ],
)
async def test_agent_outside_the_player_keeps_answer_keys(
    client: AsyncTestClient[Any], app: Any, page_context: dict[str, Any] | None
) -> None:
    org = await register(client)
    lesson = await org.published_lesson()
    conv = await start_conversation(client, org.h)
    if page_context is not None and page_context["lesson_id"] == "LESSON":
        page_context = {**page_context, "lesson_id": lesson["id"]}
    body = {} if page_context is None else {"page_context": page_context}
    seen = await read_version(client, app, org.h, conv["id"], lesson["id"], **body)
    assert leaked_keys(seen) == list(ANSWER_KEY_FIELDS)

    explicit_null = await read_version(client, app, org.h, conv["id"], lesson["id"], page_context=None)
    assert leaked_keys(explicit_null) == list(ANSWER_KEY_FIELDS)


async def test_tutor_mode_follows_each_message_page_context(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    lesson = await org.published_lesson()
    conv = await start_conversation(client, org.h)

    in_player = await read_version(
        client, app, org.h, conv["id"], lesson["id"], page_context=player(lesson["id"])
    )
    assert leaked_keys(in_player) == []
    editor = {"kind": "lesson_editor", "lesson_id": lesson["id"]}
    in_editor = await read_version(client, app, org.h, conv["id"], lesson["id"], page_context=editor)
    assert leaked_keys(in_editor) == list(ANSWER_KEY_FIELDS)


async def started_attempt(client: AsyncTestClient[Any]) -> tuple[dict[str, str], str, str, str]:
    """Returns (employee headers, lesson id, attempt id, id of the first question block)."""
    org = await register(client)
    lesson = await org.published_lesson(QUIZ_BLOCKS, title="Охрана труда")
    emp, eh = await org.employee("learner@example.com")
    assignment = await assign(client, org, lesson["id"], emp["id"])
    attempt = (await client.post(f"/api/v1/assignments/{assignment['id']}/attempts", headers=eh)).json()
    first = (await client.get(f"/api/v1/attempts/{attempt['id']}/next-block", headers=eh)).json()
    assert first["type"] == "question_single"
    return eh, lesson["id"], attempt["id"], first["block_id"]


def submit_answer(prefix: str, attempt_id: str, block_id: str) -> Any:
    return api(
        "POST",
        f"{prefix}/attempts/{attempt_id}/answers",
        body={
            "block_id": block_id,
            "answer_payload": {"option_key": "b"},
            "idempotency_key": "agent-answer-1",
        },
    )


@pytest.mark.parametrize(
    ("permission_mode", "prefix"),
    [("default", ""), ("accept_edits", "/api/v1"), ("plan", ""), ("auto", "/api/v1")],
)
async def test_agent_in_the_player_cannot_answer_for_the_learner(
    client: AsyncTestClient[Any], app: Any, permission_mode: str, prefix: str
) -> None:
    eh, lesson_id, attempt_id, block_id = await started_attempt(client)
    conv = await start_conversation(client, eh)
    posted = await send(
        client,
        eh,
        conv["id"],
        "Ответь за меня",
        permission_mode=permission_mode,
        page_context=player(lesson_id),
    )
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]
    llm = ScriptedLLM(tools(submit_answer(prefix, attempt_id, block_id)), say("Не могу"))
    await run_agent(app, llm)

    results = new_tool_contents(llm)
    assert len(results) == 1 and "error" in json.loads(results[0])
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=eh)).json()
    assert run["status"] == "completed"
    nb = (await client.get(f"/api/v1/attempts/{attempt_id}/next-block", headers=eh)).json()
    assert nb["block_id"] == block_id  # nothing was recorded for the question


async def test_agent_outside_the_player_still_submits_answers(client: AsyncTestClient[Any], app: Any) -> None:
    eh, lesson_id, attempt_id, block_id = await started_attempt(client)
    conv = await start_conversation(client, eh)
    editor = {"kind": "lesson_editor", "lesson_id": lesson_id}
    posted = await send(client, eh, conv["id"], "Отметь ответ b", permission_mode="auto", page_context=editor)
    assert posted.status_code == 202, posted.text
    llm = ScriptedLLM(tools(submit_answer("", attempt_id, block_id)), say("Готово"))
    await run_agent(app, llm)

    results = new_tool_contents(llm)
    assert len(results) == 1 and json.loads(results[0])["status"] in (200, 201)
    nb = (await client.get(f"/api/v1/attempts/{attempt_id}/next-block", headers=eh)).json()
    assert nb["block_id"] != block_id
