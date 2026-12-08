import json
from typing import Any

from litestar.testing import AsyncTestClient

from tests.conftest import bearer, register
from tests.test_ai_agent import (
    ScriptedLLM,
    api,
    last_tool_body,
    run_agent,
    say,
    send,
    start_conversation,
    tools,
)


async def read_sse(
    client: AsyncTestClient[Any], url: str, headers: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Read a Server-Sent Events response until it ends; returns [{event, id, data}]."""
    events: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    async with client.stream("GET", url, headers=headers or {}) as response:
        assert response.status_code == 200, await response.aread()
        assert response.headers["content-type"].startswith("text/event-stream")
        async for line in response.aiter_lines():
            if not line:
                if "data" in current:
                    events.append(current)
                current = {}
                continue
            if line.startswith(":"):
                continue
            key, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if key == "data":
                current["data"] = json.loads(value)
            elif key in {"event", "id"}:
                current[key] = value
    return events


async def test_live_stream_of_tokens_and_actions(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    posted = (await send(client, org.h, conv["id"], "Создай курс")).json()
    run = posted["run"]
    assert run["stream_url"].startswith(f"/api/v1/ai/runs/{run['id']}/events?ticket=")

    llm = ScriptedLLM(
        tools(api("POST", "/courses", body={"title": "Охрана труда"}, intent="Создаю курс «Охрана труда»")),
        say("Курс «Охрана труда» создан, можно добавлять уроки."),
    )
    await run_agent(app, llm)

    events = await read_sse(client, run["stream_url"])
    kinds = [e["event"] for e in events]
    assert kinds[0] == "run_status" and kinds[-1] == "run_completed"
    assert kinds.index("tool_call_started") < kinds.index("action_started") < kinds.index("action_finished")
    started = next(e["data"] for e in events if e["event"] == "action_started")
    assert started["description"] == "Создание курса «Охрана труда»"  # server-side, not model-controlled
    assert started["intent"] == "Создаю курс «Охрана труда»"
    assert started["reversible"] is True and started["destructive"] is False
    finished = next(e["data"] for e in events if e["event"] == "action_finished")
    assert finished["ok"] and finished["status"] == 201 and finished["reversibility"] == "reversible"
    assert finished["summary"].startswith("Охрана труда (id=")
    args = "".join(e["data"]["delta"] for e in events if e["event"] == "tool_call_arguments_delta")
    assert json.loads(args)["path"] == "/courses"
    text = "".join(e["data"]["text"] for e in events if e["event"] == "text_delta")
    assert text == "Курс «Охрана труда» создан, можно добавлять уроки."
    assert sum(1 for k in kinds if k == "text_delta") >= 1
    roles = [e["data"]["message"]["role"] for e in events if e["event"] == "message"]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert events[-1]["data"]["run"]["status"] == "completed"

    # resume after a disconnect: only events after Last-Event-ID
    middle = events[len(events) // 2]["id"]
    resumed = await read_sse(client, run["stream_url"], {"Last-Event-ID": middle})
    assert [e["id"] for e in resumed] == [e["id"] for e in events[len(events) // 2 + 1 :]]

    # auth: bearer header works, a foreign or missing credential does not
    url = f"/api/v1/ai/runs/{run['id']}/events"
    assert len(await read_sse(client, url, org.h)) == len(events)
    assert (await client.get(url)).status_code == 401
    other = await register(client, "Other Org")
    assert (await client.get(url, headers=other.h)).status_code == 404
    other_run = (await send(client, other.h, (await start_conversation(client, other.h))["id"], "x")).json()[
        "run"
    ]
    ticket = other_run["stream_url"].split("ticket=")[1]
    assert (await client.get(f"{url}?ticket={ticket}")).status_code == 401
    emp, eh = await org.employee("e@example.com")
    assert (await client.get(url, headers=eh)).status_code == 404  # a colleague's run is not visible


async def test_failed_run_streams_failure(client: AsyncTestClient[Any], app: Any) -> None:
    from tests.test_ai_agent import FailingLLM

    org = await register(client)
    conv = await start_conversation(client, org.h)
    run = (await send(client, org.h, conv["id"], "Привет")).json()["run"]
    await run_agent(app, FailingLLM())
    events = await read_sse(client, run["stream_url"])
    assert [e["event"] for e in events][-1] == "run_failed"
    assert events[-1]["data"]["error"] == "Сервис ИИ временно недоступен. Попробуйте ещё раз."
    assert "bad gateway" not in json.dumps(events, ensure_ascii=False)
    assert any(e["event"] == "text_delta" for e in events)  # partial output was streamed before the failure


async def test_rollback_of_a_whole_run(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    emp, _ = await org.employee("rep@example.com", department_id=sales["id"])
    conv = await start_conversation(client, org.h, permission_mode="auto")
    run_id = (
        await send(client, org.h, conv["id"], "Переименуй Sales, сделай курс с уроком и назначь rep")
    ).json()["run"]["id"]
    ids: dict[str, str] = {}

    def lesson(m: list[dict[str, Any]]) -> Any:
        ids["course"] = last_tool_body(m)["id"]
        return tools(api("POST", "/lessons", body={"title": "Урок 1", "course_id": ids["course"]}))

    def blocks(m: list[dict[str, Any]]) -> Any:
        ids["lesson"] = last_tool_body(m)["id"]
        path = f"/lessons/{ids['lesson']}/blocks"
        return tools(
            api("POST", path, body={"type": "text", "payload": {"content": "<p>Текст</p>"}}),
            api("POST", path, body={"type": "definition_card", "payload": {"term": "A", "definition": "B"}}),
        )

    llm = ScriptedLLM(
        tools(api("PATCH", f"/departments/{sales['id']}", body={"name": "Sales Team"})),
        tools(api("POST", "/courses", body={"title": "Курс"})),
        lesson,
        blocks,
        lambda m: tools(api("POST", f"/lessons/{ids['lesson']}/publish")),
        lambda m: tools(
            api("POST", "/assignments", body={"lesson_id": ids["lesson"], "employee_ids": [emp["id"]]})
        ),
        tools(
            api("POST", f"/employees/{emp['id']}/roles", body={"role_code": "methodist", "permissions": []})
        ),
        say("Готово"),
    )
    await run_agent(app, llm)

    actions = (await client.get(f"/api/v1/ai/runs/{run_id}/actions", headers=org.h)).json()
    assert [a["description"] for a in actions] == [
        "Переименование департамента «Sales» → «Sales Team»",
        "Создание курса «Курс»",
        "Создание урока «Урок 1»",
        "Добавление блока «Текст» в урок: «Текст»",
        "Добавление блока «Карточка-определение» в урок: «A»",
        "Публикация урока «Урок 1»",
        "Назначение урока сотрудникам (1)",
        "Выдача роли «methodist» сотруднику",
    ]
    assert [a["reversibility"] for a in actions].count("irreversible") == 1  # publishing
    history = (await client.get(f"/api/v1/ai/conversations/{conv['id']}/runs", headers=org.h)).json()
    assert history[0]["actions_total"] == 8 and history[0]["actions_reversible"] == 7
    assert history[0]["request"].startswith("Переименуй Sales")
    assignment_id = (await client.get(f"/api/v1/assignments?employee_id={emp['id']}", headers=org.h)).json()[
        "items"
    ][0]["id"]

    result = await client.post(f"/api/v1/ai/runs/{run_id}/rollback", headers=org.h)
    assert result.status_code == 200, result.text
    report = result.json()
    assert (report["rolled_back"], report["covered"], report["failed"], report["not_reversible"]) == (
        5,
        3,
        0,
        0,
    )
    statuses = {i["description"]: i["status"] for i in report["items"]}
    assert statuses["Публикация урока «Урок 1»"] == "covered"
    assert report["message"]["kind"] == "rollback" and "↩️ Откат запроса" in report["message"]["content"]

    assert (await client.get(f"/api/v1/departments/{sales['id']}", headers=org.h)).json()["name"] == "Sales"
    assert (await client.get(f"/api/v1/courses/{ids['course']}", headers=org.h)).status_code == 404
    assert (await client.get(f"/api/v1/lessons/{ids['lesson']}", headers=org.h)).status_code == 404
    assert (await client.get(f"/api/v1/employees/{emp['id']}/roles", headers=org.h)).json() == []
    assert (
        await client.get(f"/api/v1/assignments/{assignment_id}", headers=org.h)
    ).status_code == 404  # deleted with the lesson
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["rollback_status"] == "rolled_back" and run["rolled_back_at"]
    again = await client.post(f"/api/v1/ai/runs/{run_id}/rollback", headers=org.h)
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "NOTHING_TO_ROLLBACK"

    # the agent learns about the rollback on its next turn
    await send(client, org.h, conv["id"], "Что дальше?")
    llm = ScriptedLLM(say("ok"))
    await run_agent(app, llm)
    notes = [m["content"] for m in llm.requests[0]["messages"] if m["role"] == "assistant" and m["content"]]
    assert any(n.startswith("[System note: the user rolled back actions]") for n in notes)
    audit = (await client.get("/api/v1/audit-log?action=ai.rollback", headers=org.h)).json()["items"]
    assert audit and audit[0]["metadata"]["rolled_back"] == 5


async def test_single_action_rollback_and_irreversible(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    emp = await org.invite("bob@example.com", first_name="Bob")
    victim = await org.invite("gone@example.com")
    conv = await start_conversation(client, org.h, permission_mode="accept_edits")
    run_id = (await send(client, org.h, conv["id"], "Поправь Боба и удали gone")).json()["run"]["id"]
    llm = ScriptedLLM(
        tools(api("PATCH", f"/employees/{emp['id']}", body={"position": "Lead", "first_name": "Robert"})),
        tools(api("DELETE", f"/employees/{victim['id']}")),
        say("Сделано"),
    )
    await run_agent(app, llm)
    await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=org.h)
    await run_agent(app, llm)
    actions = (await client.get(f"/api/v1/ai/conversations/{conv['id']}/actions", headers=org.h)).json()
    patch, delete = actions
    assert patch["description"] == "Изменение сотрудника Bob bob (bob@example.com)"
    assert delete["reversibility"] == "irreversible"

    denied = await client.post(f"/api/v1/ai/actions/{delete['id']}/rollback", headers=org.h)
    assert denied.status_code == 409 and denied.json()["errors"][0]["code"] == "ACTION_NOT_REVERSIBLE"
    undone = await client.post(f"/api/v1/ai/actions/{patch['id']}/rollback", headers=org.h)
    assert undone.json()["rolled_back"] == 1
    bob = (await client.get(f"/api/v1/employees/{emp['id']}", headers=org.h)).json()
    assert bob["first_name"] == "Bob" and bob["position"] is None
    again = await client.post(f"/api/v1/ai/actions/{patch['id']}/rollback", headers=org.h)
    assert again.json()["errors"][0]["code"] == "ALREADY_ROLLED_BACK"
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["rollback_status"] == "partial"

    whole = (await client.post(f"/api/v1/ai/conversations/{conv['id']}/rollback", headers=org.h)).json()
    assert whole["not_reversible"] == 1 and whole["rolled_back"] == 0

    # session history: search and previews
    found = (await client.get("/api/v1/ai/conversations?search=Боба", headers=org.h)).json()
    assert found["total"] == 1 and found["items"][0]["runs_count"] == 1
    assert found["items"][0]["last_message_preview"].startswith("↩️ Откат")
    assert (await client.get("/api/v1/ai/conversations?search=nothing", headers=org.h)).json()["total"] == 0


async def test_rollback_reports_failures(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    emp, _ = await org.employee("e@example.com")
    conv = await start_conversation(client, org.h, permission_mode="auto")
    run_id = (await send(client, org.h, conv["id"], "Сделай урок")).json()["run"]["id"]
    ids: dict[str, str] = {}

    def add_block(m: list[dict[str, Any]]) -> Any:
        ids["lesson"] = last_tool_body(m)["id"]
        return tools(
            api(
                "POST", f"/lessons/{ids['lesson']}/blocks", body={"type": "text", "payload": {"content": "x"}}
            )
        )

    llm = ScriptedLLM(
        tools(api("POST", "/lessons", body={"title": "L"})),
        add_block,
        lambda m: tools(api("POST", f"/lessons/{ids['lesson']}/publish")),
        say("ok"),
    )
    await run_agent(app, llm)
    # the admin assigns the lesson by hand after the agent finished: it can no longer be deleted
    r = await client.post(
        "/api/v1/assignments", json={"lesson_id": ids["lesson"], "employee_ids": [emp["id"]]}, headers=org.h
    )
    assert r.status_code == 201
    report = (await client.post(f"/api/v1/ai/runs/{run_id}/rollback", headers=org.h)).json()
    statuses = {i["description"]: (i["status"], i["error"]) for i in report["items"]}
    lesson_status, lesson_error = statuses["Создание урока «L»"]
    assert lesson_status == "failed" and "ACTIVE_ASSIGNMENTS" in lesson_error
    assert statuses["Публикация урока «L»"][0] == "not_reversible"
    assert (
        statuses["Добавление блока «Текст» в урок: «x»"][0] == "failed"
    )  # block lives in the published version
    assert (await client.get(f"/api/v1/lessons/{ids['lesson']}", headers=org.h)).status_code == 200
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["rollback_status"] == "none"
    _ = bearer


def test_block_actions_are_described_in_russian() -> None:
    from app.domains.ai.actions import Ctx, match
    from app.domains.ai.runtime import _summary
    from app.domains.ai.tools import ApiResult

    spec, params = match("POST", "/api/v1/lessons/0f6c4d5e-0000-4000-8000-000000000001/blocks")

    def describe(block_type: str, payload: dict[str, Any]) -> str:
        return spec.describe(Ctx(params, {}, {"type": block_type, "payload": payload}, None, None))

    long_text = "<p>Перед сменой проверьте исправность погрузчика и наличие СИЗ: каска, перчатки, обувь.</p>"
    assert describe("text", {"content": long_text}) == (
        "Добавление блока «Текст» в урок: «Перед сменой проверьте исправность погрузчика и наличие СИЗ…»"
    )
    assert describe("question_single", {"prompt": "Что делать, если погрузчик &laquo;сломан&raquo;?"}) == (
        "Добавление блока «Вопрос с одним ответом» в урок: «Что делать, если погрузчик «сломан»?»"
    )
    assert describe("question_multiple", {"prompt": "Какие СИЗ нужны?"}).startswith(
        "Добавление блока «Вопрос с несколькими ответами»"
    )
    assert describe("question_matching", {}) == "Добавление блока «Вопрос на сопоставление» в урок"
    assert (
        describe("definition_card", {"term": "СИЗ"})
        == "Добавление блока «Карточка-определение» в урок: «СИЗ»"
    )
    assert describe("video_link", {"url": "https://www.youtube.com/watch?v=x"}) == (
        "Добавление блока «Видео» в урок: «www.youtube.com»"
    )
    assert describe("image", {"asset_id": "x"}) == "Добавление блока «Картинка» в урок"
    assert describe("hologram", {}) == "Добавление блока «hologram» в урок"

    block = {
        "id": "b1",
        "type": "question_single",
        "position": 2,
        "payload": {"prompt": "<p>Что делать?</p>"},
    }
    assert _summary(ApiResult(201, block, "application/json")) == "Вопрос с одним ответом №2: «Что делать?»"
    reordered = {"blocks": [block, block], "version": 7}
    assert _summary(ApiResult(200, reordered, "application/json")) == "блоков: 2, ревизия черновика 7"
