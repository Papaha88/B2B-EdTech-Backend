"""AI-01 for the chat assistant: questions, selected text and lesson fragments reach the model as labels."""

import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.config import get_settings
from tests.ai_pii_support import (
    CARD,
    INN,
    IVAN,
    KINDS,
    MARIA,
    PASSPORT,
    PHONE,
    PHONE_DIGITS,
    SNILS,
    Messages,
    first_label,
    labels,
    leaked,
)
from tests.conftest import register
from tests.test_ai_assistant import ask, assign, j, use

CONTACT_BLOCKS = [
    {
        "type": "text",
        "payload": {"content": f"<p>За склад отвечает {IVAN.full}, почта {IVAN.email}, телефон {PHONE}.</p>"},
    }
]


async def test_lesson_fragments_are_masked_and_the_reply_shows_real_values(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    lesson = await org.published_lesson(CONTACT_BLOCKS, title="Склад")
    emp, eh = await org.employee("worker@example.com")
    await assign(client, org, lesson["id"], emp["id"])

    def answer(messages: Messages) -> str:
        person, email = first_label(messages, "PERSON"), first_label(messages, "EMAIL")
        return j(answer=f"Обращайтесь: {person}, {email}", from_materials=True, lesson_ids=[lesson["id"]])

    llm = use(app, answer)
    r = await ask(client, eh, message="Кто отвечает за склад?", lesson_id=lesson["id"])
    assert r.status_code == 200, r.text

    assert leaked(llm.calls[0], IVAN.email, IVAN.last, PHONE_DIGITS) == []
    assert r.json()["reply"] == f"Обращайтесь: {IVAN.full}, {IVAN.email}"


async def test_every_kind_of_personal_data_in_a_question_is_replaced(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    llm = use(app, j(answer="Принято.", from_materials=False, lesson_ids=[]))
    question = (
        f"Оформи пропуск сотруднику {IVAN.full}: почта {IVAN.email}, телефон {PHONE}, "
        f"СНИЛС {SNILS}, ИНН {INN}, паспорт {PASSPORT}, зарплатная карта {CARD}"
    )
    r = await ask(client, org.h, message=question)
    assert r.status_code == 200, r.text

    sent = llm.calls[0]
    assert leaked(sent, IVAN.first, IVAN.last, IVAN.email, PHONE_DIGITS, SNILS, INN, PASSPORT, CARD) == []
    assert [kind for kind in KINDS if not labels(sent, kind)] == []


async def test_selected_text_is_masked_and_the_suggestion_is_unmasked(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)

    def improve(messages: Messages) -> str:
        return j(text=f"<p>Контакт: {first_label(messages, 'EMAIL')}</p>")

    llm = use(app, improve)
    r = await ask(
        client,
        org.h,
        "editor_improve",
        "Сократи",
        selected_text=f"<p>По всем вопросам пишите {MARIA.full} на {MARIA.email}</p>",
    )
    assert r.status_code == 200, r.text

    assert leaked(llm.calls[0], MARIA.email, MARIA.last) == []
    assert r.json()["suggestion"] == {"kind": "text", "content": f"<p>Контакт: {MARIA.email}</p>"}


async def test_thread_keeps_one_label_per_value_and_history_shows_real_values(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)

    def echo(messages: Messages) -> str:
        return j(answer=f"Записал {first_label(messages[-1], 'EMAIL')}", from_materials=False, lesson_ids=[])

    llm = use(app, echo, echo)
    first = (await ask(client, org.h, message=f"Контакт куратора: {IVAN.email}")).json()
    second = (
        await ask(
            client,
            org.h,
            message=f"Повторю: {IVAN.email}, и ещё {MARIA.email}",
            thread_id=first["thread_id"],
        )
    ).json()

    first_turn = labels(llm.calls[0][-1], "EMAIL")
    assert len(first_turn) == 1
    history_labels = [label for m in llm.calls[1][:-1] for label in labels(m, "EMAIL")]
    assert set(history_labels) == set(first_turn)
    ivan_again, maria_label = labels(llm.calls[1][-1], "EMAIL")
    assert ivan_again == first_turn[0] and maria_label != ivan_again
    assert leaked(llm.calls[1], IVAN.email, MARIA.email) == []

    assert first["reply"] == f"Записал {IVAN.email}" and second["reply"] == f"Записал {IVAN.email}"
    url = f"/api/v1/ai/chat/threads/{first['thread_id']}/messages"
    history = (await client.get(url, headers=org.h)).json()["items"]
    assert [m["content"] for m in history] == [
        f"Контакт куратора: {IVAN.email}",
        f"Записал {IVAN.email}",
        f"Повторю: {IVAN.email}, и ещё {MARIA.email}",
        f"Записал {IVAN.email}",
    ]


async def test_masking_failure_returns_503_and_nothing_reaches_the_model(
    client: AsyncTestClient[Litestar], app: Litestar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "ai_pii_key", "too-short")
    org = await register(client)
    llm = use(app, j(answer="Ответ.", from_materials=False, lesson_ids=[]))
    r = await ask(client, org.h, message=f"Напиши {IVAN.full} на {IVAN.email}")
    assert r.status_code == 503, r.text
    assert r.json()["code"] == "PII_MASKING_UNAVAILABLE"
    assert llm.calls == []


async def test_off_mode_sends_text_as_is(
    client: AsyncTestClient[Litestar], app: Litestar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "ai_pii_mode", "off")
    org = await register(client)
    llm = use(app, j(answer="Ответ.", from_materials=False, lesson_ids=[]))
    r = await ask(client, org.h, message=f"Напиши {IVAN.full} на {IVAN.email}")
    assert r.status_code == 200, r.text
    assert leaked(llm.calls[0], IVAN.full, IVAN.email) == [IVAN.full, IVAN.email]
