import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import pytest
from litestar.testing import AsyncTestClient

from app.config import get_settings
from app.domains.ai.llm import LLMResult, ToolCall
from tests.conftest import Org, register
from tests.test_ai_agent import (
    PNG,
    VISION_MODEL,
    ScriptedLLM,
    api,
    call,
    run_agent,
    say,
    send,
    start_conversation,
    tools,
)

MODES = ["default", "accept_edits", "plan", "auto"]
Outcome = Literal["run", "ask", "blocked"]

PLAN = "## План\n1. Создать курс «Охрана труда»\n2. Удалить сотрудника victim"
REVISED_PLAN = "## План v2\n1. Создать курс «Охрана труда» с уроком\n2. Удалить сотрудника victim"


@dataclass
class World:
    department_id: str
    victim_id: str
    assignment_id: str
    draft_lesson_id: str
    workspace_id: str
    template_key: str
    template_version: int
    template_subject: str
    template_body: str


async def build_world(client: AsyncTestClient[Any], org: Org) -> World:
    department = await org.department("Ops")
    victim = await org.invite("victim@example.com")
    learner, _ = await org.employee("learner@example.com")
    published = await org.published_lesson()
    assigned = await client.post(
        "/api/v1/assignments",
        json={"lesson_id": published["id"], "employee_ids": [learner["id"]]},
        headers=org.h,
    )
    assert assigned.status_code == 201, assigned.text
    assignment_id = assigned.json()[0]["id"]
    draft = await client.post("/api/v1/lessons", json={"title": "Черновик"}, headers=org.h)
    assert draft.status_code == 201, draft.text
    draft_id = draft.json()["id"]
    block = await client.post(
        f"/api/v1/lessons/{draft_id}/blocks",
        json={"type": "text", "payload": {"content": "<p>Текст</p>"}},
        headers=org.h,
    )
    assert block.status_code == 201, block.text
    workspace = await client.post("/api/v1/workspaces", json={"name": "Partner"}, headers=org.h)
    assert workspace.status_code == 201, workspace.text
    templates = (await client.get("/api/v1/notification-templates", headers=org.h)).json()
    assert templates, "the organization has notification templates"
    return World(
        department_id=department["id"],
        victim_id=victim["id"],
        assignment_id=assignment_id,
        draft_lesson_id=draft_id,
        workspace_id=workspace.json()["id"],
        template_key=templates[0]["template_key"],
        template_version=templates[0]["version"],
        template_subject=templates[0]["subject_template"],
        template_body=templates[0]["body_text_template"],
    )


OPS: dict[str, tuple[str, Callable[[World], ToolCall]]] = {
    "read_get": ("read", lambda w: api("GET", f"/departments/{w.department_id}")),
    "analytics_export": ("export", lambda w: api("GET", "/analytics/employees/export")),
    "department_create": ("edit", lambda w: api("POST", "/departments", body={"name": "New department"})),
    "lesson_create": ("edit", lambda w: api("POST", "/lessons", body={"title": "New lesson"})),
    "role_create": (
        "irreversible",  # Role creation has no agent rollback action.
        lambda w: api("POST", "/access/roles", body={"name": "New role", "permissions": ["kb.write"]}),
    ),
    "role_assign": (
        "edit",
        lambda w: api("POST", f"/employees/{w.victim_id}/roles", body={"role_code": "observer"}),
    ),
    "employee_invite": (
        "edit",
        lambda w: api(
            "POST",
            "/employees",
            body={"email": "new@example.com", "first_name": "New", "last_name": "Employee"},
        ),
    ),
    "edit_post": ("edit", lambda w: api("POST", "/courses", body={"title": "Курс от агента"})),
    "edit_put": (
        "edit",
        lambda w: api(
            "PUT",
            f"/notification-templates/{w.template_key}",
            body={
                "subject_template": f"{w.template_subject} (обновлено)",
                "body_text_template": w.template_body,
                "expected_version": w.template_version,
            },
        ),
    ),
    "edit_patch": (
        "edit",
        lambda w: api("PATCH", f"/departments/{w.department_id}", body={"name": "Ops renamed"}),
    ),
    "destructive_delete": ("destructive", lambda w: api("DELETE", f"/employees/{w.victim_id}")),
    "destructive_revoke": ("destructive", lambda w: api("POST", f"/assignments/{w.assignment_id}/revoke")),
    "destructive_archive": (
        "destructive",
        lambda w: api("POST", f"/departments/{w.department_id}/archive"),
    ),
    "irreversible_publish": (
        "irreversible",
        lambda w: api("POST", f"/lessons/{w.draft_lesson_id}/publish"),
    ),
    "irreversible_import": ("irreversible", lambda w: api("POST", "/employees/imports", body={})),
    "irreversible_invite": (
        "irreversible",
        lambda w: api("POST", f"/workspaces/{w.workspace_id}/invite", body={"email": "partner@example.com"}),
    ),
}

EXPECTED: dict[str, dict[str, Outcome]] = {
    "default": {"read": "run", "export": "ask", "edit": "ask", "destructive": "ask", "irreversible": "ask"},
    "accept_edits": {
        "read": "run",
        "export": "run",
        "edit": "run",
        "destructive": "ask",
        "irreversible": "ask",
    },
    "plan": {
        "read": "run",
        "export": "blocked",
        "edit": "blocked",
        "destructive": "blocked",
        "irreversible": "blocked",
    },
    "auto": {"read": "run", "export": "run", "edit": "run", "destructive": "run", "irreversible": "run"},
}

MATRIX = [(mode, op) for mode in MODES for op in OPS]


async def get_run(client: AsyncTestClient[Any], org: Org, run_id: str) -> dict[str, Any]:
    r = await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)
    assert r.status_code == 200, r.text
    return r.json()


async def get_conversation(client: AsyncTestClient[Any], org: Org, conversation_id: str) -> dict[str, Any]:
    r = await client.get(f"/api/v1/ai/conversations/{conversation_id}", headers=org.h)
    assert r.status_code == 200, r.text
    return r.json()


async def journal(client: AsyncTestClient[Any], org: Org, conversation_id: str) -> list[dict[str, Any]]:
    r = await client.get(f"/api/v1/ai/conversations/{conversation_id}/actions", headers=org.h)
    assert r.status_code == 200, r.text
    return r.json()


async def default_mode(client: AsyncTestClient[Any], h: dict[str, str]) -> str:
    r = await client.get("/api/v1/ai/models", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["default_permission_mode"]


def tool_result(run: dict[str, Any], tool_call: ToolCall) -> tuple[Any, bool]:
    message = next(m for m in run["messages"] if m["role"] == "tool" and m["tool_call_id"] == tool_call.id)
    return json.loads(message["content"]), message["is_error"]


def has_tool_result(run: dict[str, Any], tool_call: ToolCall) -> bool:
    return any(m["role"] == "tool" and m["tool_call_id"] == tool_call.id for m in run["messages"])


def assert_executed(run: dict[str, Any], tool_call: ToolCall) -> None:
    result, _ = tool_result(run, tool_call)
    assert isinstance(result, dict) and isinstance(result.get("status"), int), result


def assert_blocked(run: dict[str, Any], tool_call: ToolCall) -> None:
    result, is_error = tool_result(run, tool_call)
    assert result["status"] == "blocked_by_plan_mode", result
    assert is_error is True


def assert_waits_for(run: dict[str, Any], tool_call: ToolCall) -> None:
    assert run["status"] == "awaiting_confirmation", run["status"]
    args = json.loads(tool_call.arguments)
    pending = run["pending_action"]
    assert pending["method"] == args["method"]
    assert pending["path"].rstrip("/").endswith(args["path"].rstrip("/")), pending["path"]
    assert not has_tool_result(run, tool_call)


def plan_call(plan: str) -> ToolCall:
    return call("exit_plan_mode", plan=plan)


async def multipart(
    client: AsyncTestClient[Any], h: dict[str, str], conversation_id: str, content: str, **fields: str
) -> Any:
    return await client.post(
        f"/api/v1/ai/conversations/{conversation_id}/messages",
        data={"content": content, **fields},
        files=[("files", ("note.txt", "Памятка по охране труда".encode(), "text/plain"))],
        headers=h,
    )


# ------------------------------------------------------------------ mode x operation matrix


@pytest.mark.parametrize(("mode", "op"), MATRIX, ids=[f"{m}-{o}" for m, o in MATRIX])
async def test_operation_follows_the_permission_mode(
    client: AsyncTestClient[Any], app: Any, mode: str, op: str
) -> None:
    org = await register(client)
    world = await build_world(client, org)
    kind, build = OPS[op]
    expected = EXPECTED[mode][kind]
    tool_call = build(world)
    conv = await start_conversation(client, org.h, permission_mode=mode)
    assert conv["permission_mode"] == mode
    posted = await send(client, org.h, conv["id"], "Выполни операцию")
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]

    await run_agent(app, ScriptedLLM(tools(tool_call), say("Готово")))
    run = await get_run(client, org, run_id)

    if expected == "run":
        assert run["status"] == "completed", run
        assert run["pending_action"] is None
        assert_executed(run, tool_call)
    elif expected == "ask":
        assert_waits_for(run, tool_call)
        assert await journal(client, org, conv["id"]) == []
    else:
        assert run["status"] == "completed", run
        assert_blocked(run, tool_call)
        assert await journal(client, org, conv["id"]) == []

    if expected != "run":
        department = (await client.get(f"/api/v1/departments/{world.department_id}", headers=org.h)).json()
        assert department["name"] == "Ops"
        assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 200
        draft = (await client.get(f"/api/v1/lessons/{world.draft_lesson_id}", headers=org.h)).json()
        assert draft["status"] != "published"


async def test_edits_really_happen_without_confirmation_in_accept_edits(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    world = await build_world(client, org)
    conv = await start_conversation(client, org.h, permission_mode="accept_edits")
    run_id = (await send(client, org.h, conv["id"], "Переименуй отдел и создай курс")).json()["run"]["id"]
    rename = api("PATCH", f"/departments/{world.department_id}", body={"name": "Ops renamed"})
    create = api("POST", "/courses", body={"title": "Курс от агента"})
    await run_agent(app, ScriptedLLM(tools(rename, create), say("Готово")))

    run = await get_run(client, org, run_id)
    assert run["status"] == "completed"
    assert tool_result(run, create)[0]["status"] == 201
    department = (await client.get(f"/api/v1/departments/{world.department_id}", headers=org.h)).json()
    assert department["name"] == "Ops renamed"
    assert len(await journal(client, org, conv["id"])) == 2


async def test_auto_mode_executes_destructive_and_irreversible_operations(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    world = await build_world(client, org)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    run_id = (await send(client, org.h, conv["id"], "Удали victim и опубликуй урок")).json()["run"]["id"]
    delete = api("DELETE", f"/employees/{world.victim_id}")
    publish = api("POST", f"/lessons/{world.draft_lesson_id}/publish")
    await run_agent(app, ScriptedLLM(tools(delete, publish), say("Готово")))

    run = await get_run(client, org, run_id)
    assert run["status"] == "completed" and run["pending_action"] is None
    assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 404
    lesson = (await client.get(f"/api/v1/lessons/{world.draft_lesson_id}", headers=org.h)).json()
    assert lesson["status"] == "published"


@pytest.mark.parametrize("mode", MODES)
async def test_read_tools_never_need_confirmation(client: AsyncTestClient[Any], app: Any, mode: str) -> None:
    org = await register(client)
    department = await org.department("Ops")
    conv = await start_conversation(client, org.h, permission_mode=mode)
    posted = await multipart(client, org.h, conv["id"], "Прочитай файл и найди информацию")
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]
    attachment_id = posted.json()["message"]["attachments"][0]["id"]
    reads = [
        api("GET", f"/departments/{department['id']}"),
        call("describe_api_operation", method="POST", path="/api/v1/courses"),
        call("read_attachment", attachment_id=attachment_id),
        call("web_search", query="охрана труда"),
        call("read_url", url="http://127.0.0.1/"),
    ]
    await run_agent(app, ScriptedLLM(tools(*reads), say("Прочитал")))

    run = await get_run(client, org, run_id)
    assert run["status"] == "completed", run
    assert run["pending_action"] is None
    for tool_call in reads:
        result, _ = tool_result(run, tool_call)
        assert not (isinstance(result, dict) and result.get("status") == "blocked_by_plan_mode"), result
    assert tool_result(run, reads[0])[0]["status"] == 200
    assert await journal(client, org, conv["id"]) == []


@pytest.mark.parametrize("mode", MODES)
async def test_harmless_posts_count_as_reads(client: AsyncTestClient[Any], app: Any, mode: str) -> None:
    org = await register(client)
    templates = (await client.get("/api/v1/notification-templates", headers=org.h)).json()
    template = templates[0]
    conv = await start_conversation(client, org.h, permission_mode=mode)
    run_id = (await send(client, org.h, conv["id"], "Покажи превью и прочитай уведомления")).json()["run"][
        "id"
    ]
    harmless = [
        api(
            "POST",
            f"/notification-templates/{template['template_key']}/preview",
            body={
                "subject_template": template["subject_template"],
                "body_text_template": template["body_text_template"],
            },
        ),
        api("POST", "/notifications/read-all"),
        api("POST", f"/notifications/{uuid.uuid4()}/read"),
    ]
    await run_agent(app, ScriptedLLM(tools(*harmless), say("Готово")))

    run = await get_run(client, org, run_id)
    assert run["status"] == "completed", run
    assert run["pending_action"] is None
    for tool_call in harmless:
        assert_executed(run, tool_call)
    assert tool_result(run, harmless[0])[0]["status"] == 200


UPLOAD_EXPECTED: dict[str, Outcome] = {
    "default": "ask",
    "accept_edits": "run",
    "plan": "blocked",
    "auto": "run",
}


@pytest.mark.parametrize("mode", MODES)
async def test_upload_attachment_is_a_mutation(client: AsyncTestClient[Any], app: Any, mode: str) -> None:
    org = await register(client)
    lesson = (await client.post("/api/v1/lessons", json={"title": "Draft"}, headers=org.h)).json()
    conv = await start_conversation(client, org.h, model=VISION_MODEL, permission_mode=mode)
    posted = await client.post(
        f"/api/v1/ai/conversations/{conv['id']}/messages",
        data={"content": "Вставь картинку в урок"},
        files=[("files", ("pic.png", PNG, "image/png"))],
        headers=org.h,
    )
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]
    attachment_id = posted.json()["message"]["attachments"][0]["id"]
    upload = call("upload_attachment", attachment_id=attachment_id, path=f"/lessons/{lesson['id']}/images")
    await run_agent(app, ScriptedLLM(tools(upload), say("Готово")))

    run = await get_run(client, org, run_id)
    expected = UPLOAD_EXPECTED[mode]
    if expected == "run":
        assert run["status"] == "completed", run
        assert_executed(run, upload)
    elif expected == "ask":
        assert run["status"] == "awaiting_confirmation", run
        assert run["pending_action"] is not None
        assert not has_tool_result(run, upload)
    else:
        assert run["status"] == "completed", run
        assert_blocked(run, upload)
        assert await journal(client, org, conv["id"]) == []


@pytest.mark.parametrize("mode", MODES)
async def test_question_form_works_in_every_mode(client: AsyncTestClient[Any], app: Any, mode: str) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode=mode)
    run_id = (await send(client, org.h, conv["id"], "Создай документ")).json()["run"]["id"]
    question = call("ask_user", question="Что создать?", options=["Пустой документ", "Шаблон"])
    llm = ScriptedLLM(tools(question), say("Ответ получен"))
    await run_agent(app, llm)

    run = await get_run(client, org, run_id)
    assert run["status"] == "awaiting_confirmation"
    assert run["pending_action"]["kind"] == "question"
    answer = {"tool_call_id": question.id, "option": "Шаблон"}
    answered = await client.post(f"/api/v1/ai/runs/{run_id}/answer", json=answer, headers=org.h)
    assert answered.status_code == 200 and answered.json()["status"] == "queued"
    await run_agent(app, llm)
    assert (await get_run(client, org, run_id))["status"] == "completed"


# ------------------------------------------------------------------ plan mode


@pytest.mark.parametrize("mode", MODES)
async def test_exit_plan_mode_tool_is_offered_only_in_plan_mode(
    client: AsyncTestClient[Any], app: Any, mode: str
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode=mode)
    await send(client, org.h, conv["id"], "Привет")
    llm = ScriptedLLM(say("Привет"))
    await run_agent(app, llm)
    offered = llm.requests[0]["tools"]
    assert ("exit_plan_mode" in offered) is (mode == "plan")
    assert {"call_api", "ask_user"} <= set(offered)


async def start_plan_run(client: AsyncTestClient[Any], org: Org) -> tuple[dict[str, Any], str, World]:
    world = await build_world(client, org)
    conv = await start_conversation(client, org.h, permission_mode="plan")
    posted = await send(client, org.h, conv["id"], "Создай курс и удали victim")
    assert posted.status_code == 202, posted.text
    return conv, posted.json()["run"]["id"], world


async def test_plan_mode_reads_blocks_mutations_and_asks_to_approve_the_plan(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    conv, run_id, world = await start_plan_run(client, org)
    read = api("GET", f"/employees/{world.victim_id}")
    write = api("POST", "/courses", body={"title": "Охрана труда"})
    present = plan_call(PLAN)
    await run_agent(app, ScriptedLLM(tools(read, write), tools(present)))

    run = await get_run(client, org, run_id)
    assert tool_result(run, read)[0]["status"] == 200
    assert_blocked(run, write)
    assert run["status"] == "awaiting_confirmation"
    pending = run["pending_action"]
    assert pending["kind"] == "plan"
    assert pending["tool_call_id"] == present.id
    assert pending["plan"] == PLAN
    assert await journal(client, org, conv["id"]) == []
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 0
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "plan"


async def test_plan_approval_requires_an_execution_mode(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    conv, run_id, _ = await start_plan_run(client, org)
    await run_agent(app, ScriptedLLM(tools(plan_call(PLAN))))
    url = f"/api/v1/ai/runs/{run_id}/confirm"

    missing = await client.post(url, json={"approve": True}, headers=org.h)
    assert missing.status_code == 422, missing.text
    stay_in_plan = await client.post(url, json={"approve": True, "permission_mode": "plan"}, headers=org.h)
    assert stay_in_plan.status_code == 422, stay_in_plan.text
    unknown = await client.post(url, json={"approve": True, "permission_mode": "yolo"}, headers=org.h)
    assert unknown.status_code == 422, unknown.text

    run = await get_run(client, org, run_id)
    assert run["status"] == "awaiting_confirmation" and run["pending_action"]["kind"] == "plan"
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "plan"


AFTER_PLAN: dict[str, tuple[Outcome, Outcome]] = {
    "accept_edits": ("run", "ask"),
    "default": ("ask", "ask"),
    "auto": ("run", "run"),
}


@pytest.mark.parametrize("target", list(AFTER_PLAN))
async def test_approved_plan_continues_the_same_run_in_the_chosen_mode(
    client: AsyncTestClient[Any], app: Any, target: str
) -> None:
    org = await register(client)
    conv, run_id, world = await start_plan_run(client, org)
    create = api("POST", "/courses", body={"title": "Охрана труда"})
    delete = api("DELETE", f"/employees/{world.victim_id}")
    llm = ScriptedLLM(tools(plan_call(PLAN)), tools(create), tools(delete), say("Готово"), say("Готово"))
    await run_agent(app, llm)

    approved = await client.post(
        f"/api/v1/ai/runs/{run_id}/confirm",
        json={"approve": True, "permission_mode": target},
        headers=org.h,
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["id"] == run_id
    assert approved.json()["status"] == "queued"
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == target

    executed = await run_agent(app, llm)
    assert executed == [uuid.UUID(run_id)]
    run = await get_run(client, org, run_id)
    create_outcome, delete_outcome = AFTER_PLAN[target]

    if create_outcome == "ask":
        assert_waits_for(run, create)
        assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 0
        return
    assert tool_result(run, create)[0]["status"] == 201
    if delete_outcome == "ask":
        assert_waits_for(run, delete)
        assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 200
    else:
        assert run["status"] == "completed", run
        assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 404


async def test_rejected_plan_keeps_plan_mode_and_the_agent_revises_it(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    conv, run_id, _ = await start_plan_run(client, org)
    comment = "Добавь шаг с созданием урока"
    seen: dict[str, Any] = {}
    write = api("POST", "/courses", body={"title": "Охрана труда"})
    revised = plan_call(REVISED_PLAN)

    def revise(messages: list[dict[str, Any]]) -> LLMResult:
        seen["transcript"] = json.dumps(messages, ensure_ascii=False)
        return tools(write)

    llm = ScriptedLLM(tools(plan_call(PLAN)), revise, tools(revised))
    await run_agent(app, llm)

    rejected = await client.post(
        f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": False, "comment": comment}, headers=org.h
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "queued"
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "plan"

    assert await run_agent(app, llm) == [uuid.UUID(run_id)]
    assert comment in seen["transcript"]
    run = await get_run(client, org, run_id)
    assert_blocked(run, write)
    assert run["status"] == "awaiting_confirmation"
    assert run["pending_action"]["kind"] == "plan"
    assert run["pending_action"]["tool_call_id"] == revised.id
    assert run["pending_action"]["plan"] == REVISED_PLAN
    assert await journal(client, org, conv["id"]) == []


async def test_permission_mode_is_ignored_for_regular_confirmations(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    world = await build_world(client, org)
    conv = await start_conversation(client, org.h)
    assert conv["permission_mode"] == "default"
    run_id = (await send(client, org.h, conv["id"], "Удали victim и создай курс")).json()["run"]["id"]
    delete = api("DELETE", f"/employees/{world.victim_id}")
    create = api("POST", "/courses", body={"title": "Курс"})
    llm = ScriptedLLM(tools(delete), tools(create), say("Готово"))
    await run_agent(app, llm)
    assert_waits_for(await get_run(client, org, run_id), delete)

    confirmed = await client.post(
        f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True, "permission_mode": "auto"}, headers=org.h
    )
    assert confirmed.status_code == 200, confirmed.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "default"
    await run_agent(app, llm)
    run = await get_run(client, org, run_id)
    assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 404
    assert_waits_for(run, create)

    confirmed = await client.post(
        f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True, "permission_mode": "plan"}, headers=org.h
    )
    assert confirmed.status_code == 200, confirmed.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "default"
    await run_agent(app, llm)
    assert (await get_run(client, org, run_id))["status"] == "completed"
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 1


# ------------------------------------------------------------------ changing the mode


async def test_mode_change_while_run_is_queued_applies_to_the_next_tool_call(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    run_id = (await send(client, org.h, conv["id"], "Создай курс")).json()["run"]["id"]
    patched = await client.patch(
        f"/api/v1/ai/conversations/{conv['id']}", json={"permission_mode": "plan"}, headers=org.h
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "plan"

    create = api("POST", "/courses", body={"title": "Курс"})
    await run_agent(app, ScriptedLLM(tools(create), say("Не получилось")))
    run = await get_run(client, org, run_id)
    assert_blocked(run, create)
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 0


async def test_mode_change_does_not_resolve_a_pending_confirmation(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    world = await build_world(client, org)
    conv = await start_conversation(client, org.h, permission_mode="default")
    run_id = (await send(client, org.h, conv["id"], "Создай курс и удали victim")).json()["run"]["id"]
    create = api("POST", "/courses", body={"title": "Курс"})
    delete = api("DELETE", f"/employees/{world.victim_id}")
    llm = ScriptedLLM(tools(create), tools(delete), say("Готово"))
    await run_agent(app, llm)
    assert_waits_for(await get_run(client, org, run_id), create)

    patched = await client.patch(
        f"/api/v1/ai/conversations/{conv['id']}", json={"permission_mode": "auto"}, headers=org.h
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "auto"
    await run_agent(app, llm)
    run = await get_run(client, org, run_id)
    assert_waits_for(run, create)
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 0

    confirmed = await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=org.h)
    assert confirmed.status_code == 200, confirmed.text
    await run_agent(app, llm)
    run = await get_run(client, org, run_id)
    assert run["status"] == "completed", run
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 1
    assert (await client.get(f"/api/v1/employees/{world.victim_id}", headers=org.h)).status_code == 404


async def test_mode_change_does_not_resolve_a_pending_plan(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    conv, run_id, _ = await start_plan_run(client, org)
    await run_agent(app, ScriptedLLM(tools(plan_call(PLAN))))
    patched = await client.patch(
        f"/api/v1/ai/conversations/{conv['id']}", json={"permission_mode": "auto"}, headers=org.h
    )
    assert patched.status_code == 200, patched.text
    run = await get_run(client, org, run_id)
    assert run["status"] == "awaiting_confirmation"
    assert run["pending_action"]["kind"] == "plan"


async def test_invalid_permission_mode_is_rejected(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    bad_create = await client.post(
        "/api/v1/ai/conversations", json={"permission_mode": "yolo"}, headers=org.h
    )
    assert bad_create.status_code == 422, bad_create.text
    conv = await start_conversation(client, org.h, permission_mode="accept_edits")
    bad_patch = await client.patch(
        f"/api/v1/ai/conversations/{conv['id']}", json={"permission_mode": "yolo"}, headers=org.h
    )
    assert bad_patch.status_code == 422, bad_patch.text
    bad_message = await send(client, org.h, conv["id"], "Привет", permission_mode="yolo")
    assert bad_message.status_code == 422, bad_message.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "accept_edits"


# ------------------------------------------------------------------ default mode for new conversations


async def test_first_conversation_asks_permissions(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    assert await default_mode(client, org.h) == "default"
    conv = await start_conversation(client, org.h)
    assert conv["permission_mode"] == "default"
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "default"
    listed = (await client.get("/api/v1/ai/conversations", headers=org.h)).json()
    assert listed["items"][0]["permission_mode"] == "default"


async def test_new_conversation_inherits_the_last_used_mode(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    first = await start_conversation(client, org.h, permission_mode="accept_edits")
    assert first["permission_mode"] == "accept_edits"
    assert await default_mode(client, org.h) == "accept_edits"
    second = await start_conversation(client, org.h)
    assert second["permission_mode"] == "accept_edits"

    patched = await client.patch(
        f"/api/v1/ai/conversations/{second['id']}", json={"permission_mode": "auto"}, headers=org.h
    )
    assert patched.status_code == 200, patched.text
    assert await default_mode(client, org.h) == "auto"
    assert (await start_conversation(client, org.h))["permission_mode"] == "auto"

    patched = await client.patch(
        f"/api/v1/ai/conversations/{first['id']}", json={"permission_mode": "plan"}, headers=org.h
    )
    assert patched.status_code == 200, patched.text
    assert await default_mode(client, org.h) == "plan"
    assert (await start_conversation(client, org.h))["permission_mode"] == "plan"

    explicit = await start_conversation(client, org.h, permission_mode="default")
    assert explicit["permission_mode"] == "default"


async def test_last_used_mode_is_per_user(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    await start_conversation(client, org.h, permission_mode="auto")
    _, eh = await org.employee("colleague@example.com")
    assert await default_mode(client, eh) == "default"
    assert (await start_conversation(client, eh))["permission_mode"] == "default"
    other = await register(client, "Other Org")
    assert await default_mode(client, other.h) == "default"
    assert await default_mode(client, org.h) == "auto"


async def test_models_endpoint_reports_the_default_permission_mode(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    models = (await client.get("/api/v1/ai/models", headers=org.h)).json()
    assert models["default_permission_mode"] == "default"
    assert "default_model" in models and models["models"]


# ------------------------------------------------------------------ mode sent with a message


async def test_message_json_sets_the_mode_before_the_run(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    posted = await send(client, org.h, conv["id"], "Создай курс", permission_mode="auto")
    assert posted.status_code == 202, posted.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "auto"
    run_id = posted.json()["run"]["id"]
    create = api("POST", "/courses", body={"title": "Курс"})
    await run_agent(app, ScriptedLLM(tools(create), say("Готово")))
    run = await get_run(client, org, run_id)
    assert run["status"] == "completed", run
    assert tool_result(run, create)[0]["status"] == 201
    assert await default_mode(client, org.h) == "auto"


async def test_message_multipart_sets_the_mode_before_the_run(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    posted = await multipart(client, org.h, conv["id"], "Сделай курс по файлу", permission_mode="plan")
    assert posted.status_code == 202, posted.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "plan"
    run_id = posted.json()["run"]["id"]
    create = api("POST", "/courses", body={"title": "Курс"})
    llm = ScriptedLLM(tools(create), say("Сначала план"))
    await run_agent(app, llm)
    assert "exit_plan_mode" in llm.requests[0]["tools"]
    run = await get_run(client, org, run_id)
    assert_blocked(run, create)
    assert (await client.get("/api/v1/courses", headers=org.h)).json()["total"] == 0


async def test_message_without_mode_keeps_the_conversation_mode(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="accept_edits")
    posted = await send(client, org.h, conv["id"], "Привет")
    assert posted.status_code == 202, posted.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "accept_edits"
    await run_agent(app, ScriptedLLM(say("Привет")))
    posted = await multipart(client, org.h, conv["id"], "Ещё")
    assert posted.status_code == 202, posted.text
    assert (await get_conversation(client, org, conv["id"]))["permission_mode"] == "accept_edits"


def test_global_confirmation_setting_is_gone() -> None:
    assert not hasattr(get_settings(), "ai_confirm_destructive")
