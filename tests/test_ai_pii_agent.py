"""AI-01 for the admin agent: tool results, free text and web tools reach the provider as labels."""

import json

import httpx
import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.config import get_settings
from app.domains.ai import web
from app.domains.ai.llm import LLMResult
from tests.ai_pii_support import (
    IVAN,
    MARIA,
    NEW_HIRE_EMAIL,
    Messages,
    dump,
    first_label,
    labels,
    leaked,
    tool_contents,
    user_messages,
)
from tests.conftest import register
from tests.test_ai_agent import (
    ScriptedLLM,
    api,
    call,
    last_tool_body,
    run_agent,
    say,
    send,
    start_conversation,
    tools,
)
from tests.test_ai_stream_rollback import read_sse

RAW = (IVAN.email, IVAN.first, IVAN.last, MARIA.email, MARIA.first, MARIA.last)


@pytest.fixture
def web_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    queries: list[str] = []
    original_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params.get("q", ""))
        return httpx.Response(
            200, json={"results": [{"title": "Result", "url": "https://example.com/1", "content": "Text"}]}
        )

    def client(**kwargs: object) -> httpx.AsyncClient:
        return original_client(**{**kwargs, "transport": httpx.MockTransport(handler)})

    monkeypatch.setattr(web.httpx, "AsyncClient", client)
    monkeypatch.setattr(get_settings(), "ai_web_search_url", "http://searxng:8080/search")
    return queries


async def test_agent_sees_labels_in_tool_results_and_acts_on_the_right_employee(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    ivan = await org.invite(IVAN.email, first_name=IVAN.first, last_name=IVAN.last)
    maria = await org.invite(MARIA.email, first_name=MARIA.first, last_name=MARIA.last)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    posted = await send(client, org.h, conv["id"], f"Переведи сотрудника {IVAN.email} в отдел Sales")
    assert posted.status_code == 202, posted.text
    run = posted.json()["run"]
    seen: dict[str, str] = {}

    def pick(messages: Messages) -> LLMResult:
        email_label = first_label(user_messages(messages)[-1], "EMAIL")
        body = last_tool_body(messages)
        items = body["items"] if isinstance(body, dict) else body
        target = next((i for i in items if email_label and i.get("email") == email_label), None)
        if target is None:
            return say("Сотрудник не найден")
        seen.update(first=target["first_name"], last=target["last_name"], email=target["email"])
        return tools(api("PATCH", f"/employees/{target['id']}", body={"department_id": sales["id"]}))

    def report(messages: Messages) -> LLMResult:
        who = f"{seen.get('first')} {seen.get('last')} ({seen.get('email')})"
        return say(f"Готово: {who} теперь в отделе Sales.")

    llm = ScriptedLLM(tools(api("GET", "/employees")), pick, report)
    await run_agent(app, llm)

    for request in llm.requests:
        assert leaked(request["messages"], *RAW) == [], request["messages"]
    listing = tool_contents(llm.requests[1]["messages"])[0]
    assert ivan["id"] in listing and maria["id"] in listing
    assert labels(listing, "EMAIL") and labels(listing, "PERSON")

    moved = (await client.get(f"/api/v1/employees/{ivan['id']}", headers=org.h)).json()
    untouched = (await client.get(f"/api/v1/employees/{maria['id']}", headers=org.h)).json()
    assert moved["department_id"] == sales["id"] and untouched["department_id"] is None

    expected = f"Готово: {IVAN.full} ({IVAN.email}) теперь в отделе Sales."
    finished = (await client.get(f"/api/v1/ai/runs/{run['id']}", headers=org.h)).json()
    assert finished["status"] == "completed"
    assert finished["messages"][-1]["content"] == expected

    events = await read_sse(client, run["stream_url"])
    deltas = [e["data"]["text"] for e in events if e["event"] == "text_delta"]
    assert "".join(deltas) == expected
    assert all("[" not in d and "]" not in d for d in deltas), deltas


async def test_labels_in_tool_arguments_are_replaced_with_real_values(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    conv = await start_conversation(client, org.h, permission_mode="auto")
    posted = await send(client, org.h, conv["id"], f"Пригласи нового сотрудника {NEW_HIRE_EMAIL} в Sales")
    run = posted.json()["run"]

    def invite(messages: Messages) -> LLMResult:
        email_label = first_label(user_messages(messages)[-1], "EMAIL")
        if email_label is None:
            return say("Нет метки")
        body = {
            "email": email_label,
            "first_name": "Новый",
            "last_name": "Сотрудник",
            "department_id": sales["id"],
        }
        return tools(api("POST", "/employees", body=body))

    def report(messages: Messages) -> LLMResult:
        return say(f"Приглашение отправлено на {first_label(user_messages(messages)[-1], 'EMAIL')}")

    llm = ScriptedLLM(invite, report)
    await run_agent(app, llm)

    assert leaked(llm.requests[0]["messages"], NEW_HIRE_EMAIL) == []
    employees = (await client.get("/api/v1/employees", headers=org.h)).json()["items"]
    emails = {e["email"] for e in employees}
    assert NEW_HIRE_EMAIL in emails and not any(e.startswith("[") for e in emails)
    finished = (await client.get(f"/api/v1/ai/runs/{run['id']}", headers=org.h)).json()
    assert finished["messages"][-1]["content"] == f"Приглашение отправлено на {NEW_HIRE_EMAIL}"


async def test_same_value_keeps_its_label_across_turns_of_a_dialog(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    await send(client, org.h, conv["id"], f"Запомни контакт {IVAN.email}")
    first = ScriptedLLM(say("Запомнил"))
    await run_agent(app, first)
    await send(client, org.h, conv["id"], f"Напиши {IVAN.email} и {MARIA.email}")
    second = ScriptedLLM(say("Ок"))
    await run_agent(app, second)

    first_turn = labels(user_messages(first.requests[0]["messages"])[-1], "EMAIL")
    history = user_messages(second.requests[0]["messages"])
    assert len(first_turn) == 1
    assert labels(history[0], "EMAIL") == first_turn
    ivan_again, maria_label = labels(history[-1], "EMAIL")
    assert ivan_again == first_turn[0] and maria_label != ivan_again
    assert leaked(second.requests[0]["messages"], IVAN.email, MARIA.email) == []

    detail = (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).json()
    user_texts = [m["content"] for m in detail["messages"] if m["role"] == "user"]
    assert user_texts == [f"Запомни контакт {IVAN.email}", f"Напиши {IVAN.email} и {MARIA.email}"]


async def test_web_search_receives_labels_not_personal_data(
    client: AsyncTestClient[Litestar], app: Litestar, web_requests: list[str]
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    await send(client, org.h, conv["id"], f"Найди публикации {IVAN.full}, почта {IVAN.email}")

    def search(messages: Messages) -> LLMResult:
        query = user_messages(messages)[-1]["content"]
        return tools(call("web_search", query=str(query)))

    llm = ScriptedLLM(search, say("Нашёл"))
    await run_agent(app, llm)

    assert web_requests, "web_search was not called"
    sent = web_requests[0]
    assert leaked(sent, IVAN.email, IVAN.last) == []
    assert labels(sent, "EMAIL") and labels(sent, "PERSON")
    tool_result = json.loads(tool_contents(llm.requests[1]["messages"])[0])
    assert "error" not in tool_result, tool_result


async def test_agent_conversation_with_personal_data_in_history_is_masked_as_a_whole(
    client: AsyncTestClient[Litestar], app: Litestar
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    await send(client, org.h, conv["id"], f"Кто такой {IVAN.full}?")

    def echo(messages: Messages) -> LLMResult:
        return say(f"Это {first_label(user_messages(messages)[-1], 'PERSON')}")

    await run_agent(app, ScriptedLLM(echo))
    await send(client, org.h, conv["id"], "Спасибо")
    follow = ScriptedLLM(say("Пожалуйста"))
    await run_agent(app, follow)

    request = follow.requests[0]["messages"]
    assert leaked(request, IVAN.first, IVAN.last) == [], dump(request)
    detail = (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).json()
    replies = [m["content"] for m in detail["messages"] if m["role"] == "assistant"]
    assert replies[0] == f"Это {IVAN.full}"
