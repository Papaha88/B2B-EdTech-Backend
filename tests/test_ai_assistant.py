import asyncio
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.db.models import AIChatMessage, Assignment, Attempt, Block
from app.db.session import get_sessionmaker
from app.domains.ai.llm import LLMError, LLMResult
from tests.conftest import register

URL = "/api/v1/ai/chat/messages"
Step = str | Callable[[list[dict[str, Any]]], str]

SAFETY_BLOCKS = [
    {
        "type": "text",
        "payload": {"content": "<p>На складе каска обязательна. Погрузчик проверяют перед сменой.</p>"},
    },
    {
        "type": "question_single",
        "payload": {
            "prompt": "Что надеть на складе?",
            "options": {"a": "Кепку", "b": "Каску"},
            "correct_option_key": "b",
        },
    },
    {"type": "definition_card", "payload": {"term": "СИЗ", "definition": "Средства индивидуальной защиты"}},
]
SECRET_BLOCKS = [{"type": "text", "payload": {"content": "<p>Секретный регламент премий директора.</p>"}}]


class FakeChatLLM:
    """Scripted model for the synchronous assistant; remembers every prompt it was given."""

    def __init__(self, *script: Step) -> None:
        self.script = list(script)
        self.calls: list[list[dict[str, Any]]] = []

    def then(self, *script: Step) -> FakeChatLLM:
        self.script.extend(script)
        return self

    async def complete(
        self, *, model: Any, messages: list[dict[str, Any]], tools: list[Any], on_delta: Any = None
    ) -> LLMResult:
        assert tools == []
        self.calls.append(messages)
        step = self.script.pop(0)
        content = step(messages) if callable(step) else step
        return LLMResult(content=content, prompt_tokens=120, completion_tokens=40)

    @property
    def last_prompt(self) -> str:
        return self.calls[-1][-1]["content"]


def j(**data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def use(app: Any, *script: Step) -> FakeChatLLM:
    app.state.assistant_llm = FakeChatLLM(*script)
    return app.state.assistant_llm


async def ask(
    client: AsyncTestClient[Any], h: dict[str, str], action: str = "qa", message: str = "", **kw: Any
) -> Any:
    body: dict[str, Any] = {"message": message, "action_type": action}
    if "thread_id" in kw:
        body["thread_id"] = kw.pop("thread_id")
    body["context"] = kw
    return await client.post(URL, json=body, headers=h)


async def assign(
    client: AsyncTestClient[Any], org: Any, lesson_id: str, employee_id: str, **extra: Any
) -> dict[str, Any]:
    r = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": lesson_id, "employee_ids": [employee_id], **extra},
        headers=org.h,
    )
    assert r.status_code == 201, r.text
    return r.json()[0]


async def test_qa_respects_assignments_tenants_and_hides_answer_keys(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client, "Alpha")
    safety = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    secret = await org.published_lesson(SECRET_BLOCKS, title="Премии")
    draft = (await client.post("/api/v1/lessons", json={"title": "Черновик"}, headers=org.h)).json()
    await client.post(f"/api/v1/lessons/{draft['id']}/blocks", json=SAFETY_BLOCKS[1], headers=org.h)
    emp, eh = await org.employee("worker@example.com")
    assignment = await assign(client, org, safety["id"], emp["id"])
    other = await register(client, "Beta")
    foreign = await other.published_lesson(SECRET_BLOCKS, title="Чужой урок")

    llm = use(
        app, j(answer="Каска обязательна.", from_materials=True, lesson_ids=[safety["id"], secret["id"], "x"])
    )
    r = await ask(
        client, eh, message="Нужна ли каска на складе?", lesson_id=safety["id"], page_type="lesson_player"
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reply"] == "Каска обязательна." and body["is_from_knowledge_base"] is True
    # the model cited a lesson it was never shown and a garbage id: only the verified one survives
    assert body["sources"] == [
        {
            "lesson_id": safety["id"],
            "title": "Охрана труда",
            "url": f"/lessons/{safety['id']}",
            "available": True,
            "kind": "lesson",
            "document_id": None,
            "block_id": None,
        }
    ]
    assert body["quota"] == {"remaining_today": 9, "limit_today": 10} and body["action_type"] == "qa"
    prompt = llm.last_prompt
    assert "каска обязательна" in prompt and "Что надеть на складе?" in prompt
    assert "Секретный регламент" not in prompt  # unassigned lesson of the same company
    assert (
        "Правильный ответ" not in prompt and "correct_option_key" not in prompt
    )  # no answer keys for employees

    # lessons the employee may not see are indistinguishable from missing ones, and the model is not called
    calls = len(llm.calls)
    for lesson_id in (secret["id"], draft["id"], foreign["id"]):
        denied = await ask(client, eh, message="Расскажи", lesson_id=lesson_id)
        assert denied.status_code == 404 and denied.json()["detail"] == "Lesson not found"
    assert len(llm.calls) == calls

    # without an open lesson the context is built from assigned lessons only
    llm.then(j(answer="Не знаю из материалов, но обычно…", from_materials=False, lesson_ids=[safety["id"]]))
    general = (await ask(client, eh, message="Какие премии у директора?")).json()
    assert general["is_from_knowledge_base"] is False and general["sources"] == []
    assert "Секретный регламент" not in llm.last_prompt and "Чужой урок" not in llm.last_prompt

    llm.then("Просто текст без JSON")
    free = (await ask(client, eh, message="Привет")).json()
    assert free["reply"] == "Просто текст без JSON" and free["is_from_knowledge_base"] is False

    # the admin sees drafts of the own company (with keys), never another company's lessons
    llm.then(j(answer="В черновике один вопрос.", from_materials=True, lesson_ids=[draft["id"]]))
    admin = (await ask(client, org.h, message="Что в черновике?", lesson_id=draft["id"])).json()
    assert admin["sources"][0]["lesson_id"] == draft["id"] and "Правильный ответ: b" in llm.last_prompt
    assert (await ask(client, org.h, message="?", lesson_id=foreign["id"])).status_code == 404
    assert (await ask(client, other.h, message="?", lesson_id=safety["id"])).status_code == 404

    # a revoked assignment removes the lesson from the employee's context immediately
    await client.post(f"/api/v1/assignments/{assignment['id']}/revoke", headers=org.h)
    assert (await ask(client, eh, message="Нужна ли каска?", lesson_id=safety["id"])).status_code == 404
    llm.then(j(answer="Материалов нет.", from_materials=False, lesson_ids=[]))
    await ask(client, eh, message="Нужна ли каска?")
    assert "каска обязательна" not in llm.last_prompt


async def test_threads_history_and_validation(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    emp, eh = await org.employee("a@example.com")
    _, other_h = await org.employee("b@example.com")
    llm = use(app, j(answer="Первый ответ", from_materials=False, lesson_ids=[]))
    first = (await ask(client, eh, message="Первый вопрос")).json()
    llm.then(j(answer="Второй ответ", from_materials=False, lesson_ids=[]))
    second = (await ask(client, eh, message="Второй вопрос", thread_id=first["thread_id"])).json()
    assert second["thread_id"] == first["thread_id"]
    turns = [(m["role"], m["content"]) for m in llm.calls[-1][1:-1]]
    assert turns == [
        ("user", "Первый вопрос"),
        ("assistant", "Первый ответ"),
    ]  # history goes into the context

    threads = (await client.get("/api/v1/ai/chat/threads", headers=eh)).json()
    assert threads["total"] == 1 and threads["items"][0]["title"] == "Первый вопрос"
    history = (await client.get(f"/api/v1/ai/chat/threads/{first['thread_id']}/messages", headers=eh)).json()
    assert [m["role"] for m in history["items"]] == ["user", "assistant", "user", "assistant"]

    # another user (even of the same company) cannot read or continue the thread
    assert (await client.get("/api/v1/ai/chat/threads", headers=other_h)).json()["total"] == 0
    assert (
        await client.get(f"/api/v1/ai/chat/threads/{first['thread_id']}/messages", headers=other_h)
    ).status_code == 404
    assert (await ask(client, other_h, message="x", thread_id=first["thread_id"])).status_code == 404

    too_long = await ask(client, eh, message="я" * 2001)
    assert too_long.status_code == 422 and too_long.json()["errors"][0]["code"] == "MESSAGE_TOO_LONG"
    bad_action = await client.post(URL, json={"message": "x", "action_type": "hack"}, headers=eh)
    assert bad_action.status_code == 422
    assert (await client.post(URL, json={"message": "x"})).status_code == 401


async def test_summarize_returns_five_to_seven_bullets(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    lesson = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    emp, eh = await org.employee("a@example.com")
    await assign(client, org, lesson["id"], emp["id"])

    missing = await ask(client, eh, "summarize")
    assert missing.status_code == 422 and missing.json()["errors"][0]["code"] == "LESSON_REQUIRED"

    llm = use(app, j(bullets=[f"Мысль {i}" for i in range(1, 10)]))
    long = (await ask(client, eh, "summarize", lesson_id=lesson["id"])).json()
    assert long["reply"].count("•") == 7 and long["is_from_knowledge_base"] is True
    assert long["sources"][0]["lesson_id"] == lesson["id"]
    assert "Правильный ответ" not in llm.last_prompt

    llm.then(j(bullets=["Одна", "Две", "Три"]), j(bullets=["1", "2", "3", "4", "5"]))
    calls = len(llm.calls)
    short = (await ask(client, eh, "summarize", lesson_id=lesson["id"])).json()
    assert short["reply"].count("•") == 5 and len(llm.calls) == calls + 2  # one corrective retry


async def test_quiz_me_asks_three_questions_without_touching_progress(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    lesson = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    emp, eh = await org.employee("a@example.com")
    assignment = await assign(client, org, lesson["id"], emp["id"])

    llm = use(app, j(questions=["Зачем каска?", "Когда проверяют погрузчик?", "Что такое СИЗ?"]))
    start = (await ask(client, eh, "quiz_me", lesson_id=lesson["id"])).json()
    assert "Вопрос 1 из 3" in start["reply"] and "Зачем каска?" in start["reply"]
    assert start["quiz"] == {"question_number": 1, "total": 3, "finished": False}
    thread = start["thread_id"]

    llm.then(j(verdict="correct", comment="Верно, каска защищает голову."))
    second = (
        await ask(client, eh, "quiz_me", "Чтобы защитить голову", thread_id=thread, lesson_id=lesson["id"])
    ).json()
    assert second["reply"].startswith("Верно") and "Вопрос 2 из 3" in second["reply"]
    assert second["quiz"]["question_number"] == 2 and second["quiz"]["verdict"] == "correct"
    assert "Ответ сотрудника: Чтобы защитить голову" in llm.last_prompt

    llm.then(j(verdict="partial", comment="Почти: перед каждой сменой."))
    third = (await ask(client, eh, "quiz_me", "Иногда", thread_id=thread)).json()
    assert "Вопрос 3 из 3" in third["reply"]

    llm.then(j(verdict="incorrect", comment="Нет, это средства индивидуальной защиты."))
    final = (await ask(client, eh, "quiz_me", "Не знаю", thread_id=thread)).json()
    assert final["quiz"]["finished"] is True
    assert "Тренировка завершена: верно 1 из 3, частично — 1" in final["reply"]
    assert "не влияет на ваш прогресс" in final["reply"]

    # the trainer never changes official progress: no attempts, the assignment is untouched
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
        status = await session.scalar(select(Assignment.status).where(Assignment.id == assignment["id"]))
        assert status == "assigned"

    # after the third answer the next quiz_me starts a new round
    llm.then(j(questions=["A?", "B?", "C?"]))
    again = (await ask(client, eh, "quiz_me", thread_id=thread, lesson_id=lesson["id"])).json()
    assert "Вопрос 1 из 3" in again["reply"]


async def test_editor_scenarios_only_suggest(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    lesson = await org.published_lesson(SAFETY_BLOCKS, title="Охрана труда")
    emp, eh = await org.employee("a@example.com")
    await assign(client, org, lesson["id"], emp["id"])
    llm = use(app)

    for action in ("editor_improve", "editor_generate_block", "analytics"):
        denied = await ask(client, eh, action, "тема", selected_text="текст", lesson_id=lesson["id"])
        assert denied.status_code == 403, action
    assert llm.calls == []

    no_text = await ask(client, org.h, "editor_improve", "Сократи")
    assert no_text.status_code == 422

    llm.then(j(text="<p>Каска обязательна.</p><script>alert(1)</script>"))
    improved = (
        await ask(
            client,
            org.h,
            "editor_improve",
            "Сократи",
            selected_text="<p>На складе каска…</p>",
            lesson_id=lesson["id"],
        )
    ).json()
    assert improved["suggestion"] == {"kind": "text", "content": "<p>Каска обязательна.</p>"}
    assert improved["is_from_knowledge_base"] is False and improved["sources"] == []

    three = j(
        prompt="Что обязательно?", options={"a": "Каска", "b": "Кепка", "c": "Шляпа"}, correct_option_key="a"
    )
    four = j(
        prompt="Что обязательно?",
        options={"a": "Каска", "b": "Кепка", "c": "Шляпа", "d": "Панама"},
        correct_option_key="a",
    )
    llm.then(three, four)
    question = (
        await ask(
            client,
            org.h,
            "editor_generate_block",
            "СИЗ на складе",
            block_type="question_single",
            lesson_id=lesson["id"],
        )
    ).json()
    block = question["suggestion"]["block"]
    assert block["type"] == "question_single" and len(block["payload"]["options"]) == 4
    assert block["payload"]["correct_option_key"] == "a" and "✓ a) Каска" in question["reply"]

    llm.then(j(term="СИЗ", definition="Средства индивидуальной защиты"))
    card = (await ask(client, org.h, "editor_generate_block", "СИЗ", block_type="definition_card")).json()
    assert card["suggestion"]["block"] == {
        "type": "definition_card",
        "payload": {"term": "СИЗ", "definition": "Средства индивидуальной защиты"},
    }
    unsupported = await ask(client, org.h, "editor_generate_block", "тема", block_type="video_link")
    assert (
        unsupported.status_code == 422 and unsupported.json()["errors"][0]["code"] == "UNSUPPORTED_BLOCK_TYPE"
    )

    # nothing was inserted or published: the lesson still has its three blocks and one version
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Block)) == 3
    versions = (await client.get(f"/api/v1/lessons/{lesson['id']}/versions", headers=org.h)).json()
    assert [v["status"] for v in versions] == ["published"]


async def test_recommend_stays_within_assignments(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    emp, eh = await org.employee("a@example.com")
    llm = use(app)
    nothing = (await ask(client, eh, "recommend")).json()
    assert "нет незавершённых" in nothing["reply"] and llm.calls == []  # no model call, nothing to invent

    later = await org.published_lesson(title="Позже")
    soon = await org.published_lesson(title="Скоро")
    free = await org.published_lesson(title="Без срока")
    unassigned = await org.published_lesson(title="Не назначен")
    await assign(client, org, later["id"], emp["id"], due_at="2031-06-01T00:00:00+00:00")
    await assign(client, org, soon["id"], emp["id"], due_at="2031-01-01T00:00:00+00:00", is_required=True)
    await assign(client, org, free["id"], emp["id"])

    llm.then(
        j(text="Начните со «Скоро», затем «Позже».", lesson_ids=[soon["id"], unassigned["id"], later["id"]])
    )
    rec = (await ask(client, eh, "recommend", "Что мне поучить дальше?")).json()
    assert [s["title"] for s in rec["sources"]] == ["Скоро", "Позже"]  # the unassigned lesson is dropped
    prompt = llm.last_prompt
    assert prompt.index("«Скоро»") < prompt.index("«Позже»") < prompt.index("«Без срока»")
    assert "Не назначен" not in prompt and "обязательный" in prompt

    llm.then("ерунда", "снова ерунда")  # the model fails twice -> deterministic server-side recommendation
    fallback = (await ask(client, eh, "recommend")).json()
    assert fallback["reply"].startswith("Советую начать с урока «Скоро»")
    assert [s["title"] for s in fallback["sources"]] == ["Скоро", "Позже", "Без срока"]
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Assignment)) == 3  # nothing was assigned


async def test_analytics_numbers_come_from_the_server(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    sales = await org.department("Продажи")
    lesson = await org.published_lesson(title="Скрипты продаж")
    emp, _ = await org.employee("ivan@example.com", first_name="Иван", department_id=sales["id"])
    await assign(client, org, lesson["id"], emp["id"], due_at="2020-01-01T00:00:00+00:00")
    other = await register(client, "Beta")
    await other.published_lesson(title="Чужой урок")

    llm = use(app, "Отстаёт Иван ivan (Продажи): 1 назначение не завершено, 1 просрочено.")
    r = (await ask(client, org.h, "analytics", "Кто отстаёт?")).json()
    assert r["reply"].startswith("Отстаёт Иван") and r["is_from_knowledge_base"] is True
    facts = llm.last_prompt
    assert "Активных сотрудников: 2." in facts and "просрочено: 1" in facts
    assert "- «Скрипты продаж»: 1 / 0 / нет данных" in facts
    assert "Иван" not in facts and "ivan" not in facts
    person = r"\[PERSON_\d+(?:\.\w+)?\]"
    assert re.search(rf"- {person}(?: {person})* \(Продажи\): 1 / 1 / 0", facts), facts
    assert "Чужой урок" not in facts  # tenant isolation in the summary

    llm.then("Средний балл 97%, отстают 42 человека.", "Теперь 98% и 41 человек.")
    guarded = (await ask(client, org.h, "analytics", "Какой средний балл?")).json()
    assert guarded["reply"].startswith(
        "Сводка успеваемости компании"
    )  # invented numbers never reach the admin
    assert "97" not in guarded["reply"] and "98" not in guarded["reply"]


async def test_provider_failures_leave_no_trace(
    client: AsyncTestClient[Any], app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)

    def boom(_: Any) -> str:
        raise LLMError("AI provider returned HTTP 500: secret-key-123")

    use(app, boom)
    failed = await ask(client, org.h, message="Привет")
    assert failed.status_code == 502
    body = failed.json()
    assert body["code"] == "AI_PROVIDER_ERROR" and body["retryable"] is True
    assert "secret-key-123" not in failed.text  # provider details never reach the client
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(AIChatMessage)) == 0
    assert (await client.get("/api/v1/ai/chat/threads", headers=org.h)).json()["total"] == 0

    class SlowLLM:
        async def complete(self, **_: Any) -> LLMResult:
            await asyncio.sleep(5)
            return LLMResult(content="late")

    app.state.assistant_llm = SlowLLM()
    monkeypatch.setattr(get_settings(), "ai_assistant_timeout_seconds", 0.05)
    slow = await ask(client, org.h, message="Привет")
    assert slow.status_code == 504 and slow.json()["reason"] == "timeout"

    monkeypatch.setattr(get_settings(), "ai_api_key", "")
    off = await ask(client, org.h, message="Привет")
    assert off.status_code == 503 and off.json()["code"] == "AI_NOT_CONFIGURED"
