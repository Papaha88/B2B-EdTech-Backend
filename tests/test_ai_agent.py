import io
import json
import re
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select

from app.config import get_settings
from app.db.base import AIRunStatus, UserStatus
from app.db.models import (
    AIAction,
    AIRun,
    Assignment,
    AuditRecord,
    Course,
    Lesson,
    ProjectTask,
    ProjectTaskAssignee,
    ProjectTaskDependency,
    User,
)
from app.db.session import get_sessionmaker
from app.domains.ai.attachments import detect, extract_text_sync
from app.domains.ai.catalog import ModelSpec, get_catalog
from app.domains.ai.llm import Delta, LLMError, LLMResult, ToolCall
from app.domains.ai.runtime import AgentDeps, execute_run
from app.domains.ai.stream import get_event_bus
from app.domains.ai.tools import ApiGateway
from app.workers.ai import claim_next_run
from tests.conftest import events, register

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VISION_MODEL = "gpt-6.1-sol"

Step = LLMResult | Callable[[list[dict[str, Any]]], LLMResult]


class ScriptedLLM:
    """Fake OpenAI-compatible model: replays a script; steps may look at the conversation so far."""

    def __init__(self, *script: Step) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        model: ModelSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: Any = None,
    ) -> LLMResult:
        self.requests.append(
            {"model": model.id, "messages": messages, "tools": [t["function"]["name"] for t in tools]}
        )
        step = self.script.pop(0)
        result = step(messages) if callable(step) else step
        if on_delta is not None:  # stream like a real provider: small text pieces, then tool calls
            content = result.content or ""
            for i in range(0, len(content), 7):
                await on_delta(Delta("text", content[i : i + 7]))
            for index, c in enumerate(result.tool_calls):
                await on_delta(Delta("tool_call", index=index, tool_call_id=c.id, name=c.name))
                half = len(c.arguments) // 2
                for piece in (c.arguments[:half], c.arguments[half:]):
                    await on_delta(Delta("tool_arguments", piece, index=index, tool_call_id=c.id))
        return result


class FailingLLM:
    async def complete(self, **kwargs: Any) -> LLMResult:
        await kwargs["on_delta"](Delta("text", "Начинаю"))
        raise LLMError("AI provider returned HTTP 502: bad gateway")


def call(name: str, **args: Any) -> ToolCall:
    return ToolCall(id=f"call_{uuid.uuid4().hex[:12]}", name=name, arguments=json.dumps(args))


def api(method: str, path: str, **kw: Any) -> ToolCall:
    return call("call_api", method=method, path=path, **kw)


def tools(*calls: ToolCall) -> LLMResult:
    return LLMResult(content=None, tool_calls=list(calls), prompt_tokens=100, completion_tokens=20)


def say(text: str) -> LLMResult:
    return LLMResult(content=text, prompt_tokens=50, completion_tokens=10)


def last_tool_body(messages: list[dict[str, Any]]) -> Any:
    tool_msg = next(m for m in reversed(messages) if m["role"] == "tool")
    return json.loads(tool_msg["content"])["body"]


async def run_agent(app: Any, llm: Any) -> list[uuid.UUID]:
    """Execute every queued run like the worker does."""
    deps = AgentDeps(get_sessionmaker(), llm, ApiGateway(app), get_settings(), get_event_bus())
    executed = []
    while (run_id := await claim_next_run(get_sessionmaker())) is not None:
        await execute_run(deps, run_id)
        executed.append(run_id)
    await deps.gateway.aclose()
    return executed


async def start_conversation(client: AsyncTestClient[Any], h: dict[str, str], **body: Any) -> dict[str, Any]:
    r = await client.post("/api/v1/ai/conversations", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


async def send(
    client: AsyncTestClient[Any], h: dict[str, str], conversation_id: str, content: str, **kw: Any
) -> Any:
    url = f"/api/v1/ai/conversations/{conversation_id}/messages"
    if "files" in kw:
        data = {"content": content, **({"model": kw["model"]} if kw.get("model") else {})}
        return await client.post(url, data=data, files=kw["files"], headers=h)
    return await client.post(url, json={"content": content, **kw}, headers=h)


async def test_models_catalog_is_configurable(
    client: AsyncTestClient[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    r = (await client.get("/api/v1/ai/models", headers=org.h)).json()
    assert r["default_model"] == "glm-5.3"
    by_id = {m["id"]: m for m in r["models"]}
    assert set(by_id) == {"gpt-6.1-sol", "glm-5.3-flash", "glm-5.3", "deepseek-v4.1-flash-1017"}
    assert by_id["gpt-6.1-sol"]["supports_images"]
    assert by_id["glm-5.3"]["is_default"]
    assert not by_id["glm-5.3"]["supports_images"]

    custom = tmp_path / "models.toml"
    custom.write_text(
        'default_model = "custom-vision"\n[[models]]\nid = "custom-vision"\nsupports_images = true\n'
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "ai_models_file", str(custom))
    monkeypatch.setattr(settings, "ai_max_files_per_message", 3)
    monkeypatch.setattr(settings, "ai_attachment_max_bytes", 1024)
    monkeypatch.setattr(settings, "ai_message_max_bytes", 2048)
    r = (await client.get("/api/v1/ai/models", headers=org.h)).json()
    attachments = r.pop("attachments")
    assert {".jpeg", ".webp"} <= set(attachments["image_extensions"])
    assert {".pdf", ".markdown", ".htm"} <= set(attachments["document_extensions"])
    assert attachments["max_files"] == 3
    assert attachments["max_file_size_bytes"] == 1024
    assert attachments["max_total_size_bytes"] == 2048
    assert r == {
        "default_model": "custom-vision",
        "default_permission_mode": "default",
        "models": [
            {
                "id": "custom-vision",
                "name": "custom-vision",
                "supports_images": True,
                "supports_documents": False,
                "supports_tools": True,
                "document_mode": "text",
                "streaming": True,
                "is_default": True,
            }
        ],
    }
    conv = await start_conversation(client, org.h)
    assert conv["model"] == "custom-vision"
    bad = await client.post("/api/v1/ai/conversations", json={"model": VISION_MODEL}, headers=org.h)
    assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "UNKNOWN_MODEL"


async def test_agent_builds_course_and_assigns_with_admin_rights(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    emp, _ = await org.employee("seller@example.com", department_id=sales["id"])
    conv = await start_conversation(client, org.h, permission_mode="auto")
    assert conv["model"] == get_catalog().default_model and conv["title"] == "Новый диалог"

    posted = await send(
        client, org.h, conv["id"], "Сделай курс по продажам с одним уроком и назначь отделу Sales"
    )
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]
    assert posted.json()["run"]["status"] == "queued"
    busy = await send(client, org.h, conv["id"], "ещё")
    assert busy.status_code == 409 and busy.json()["errors"][0]["code"] == "RUN_IN_PROGRESS"

    state: dict[str, Any] = {}

    def create_lesson(messages: list[dict[str, Any]]) -> LLMResult:
        state["course"] = last_tool_body(messages)["id"]
        return tools(
            api("POST", "/api/v1/lessons", body={"title": "Холодные звонки", "course_id": state["course"]})
        )

    def add_blocks(messages: list[dict[str, Any]]) -> LLMResult:
        state["lesson"] = last_tool_body(messages)["id"]
        path = f"/api/v1/lessons/{state['lesson']}/blocks"
        return tools(
            api("POST", path, body={"type": "text", "payload": {"content": "<p>Скрипт звонка</p>"}}),
            api(
                "POST",
                path,
                body={
                    "type": "question_single",
                    "payload": {
                        "prompt": "Первый шаг?",
                        "options": {"a": "Приветствие", "b": "Цена"},
                        "correct_option_key": "a",
                    },
                },
            ),
        )

    llm = ScriptedLLM(
        tools(api("GET", "/departments", query={"search": "Sales"})),
        tools(api("POST", "/courses", body={"title": "Продажи 101"})),
        create_lesson,
        add_blocks,
        lambda m: tools(api("POST", f"/lessons/{state['lesson']}/publish")),
        lambda m: tools(
            api("POST", "/assignments", body={"course_id": state["course"], "department_ids": [sales["id"]]})
        ),
        say("Готово: курс «Продажи 101» создан и назначен отделу Sales."),
    )
    assert await run_agent(app, llm) == [uuid.UUID(run_id)]

    # system prompt carries the API catalog and the agent never sees its own /ai API
    system = llm.requests[0]["messages"][0]["content"]
    assert "POST /api/v1/lessons/{lesson_id}/blocks" in system and "/api/v1/ai/" not in system
    assert set(llm.requests[0]["tools"]) == {
        "call_api",
        "describe_api_operation",
        "read_attachment",
        "upload_attachment",
        "web_search",
        "read_url",
        "ask_user",
        "load_skill",
        "propose_memory_update",
    }
    assert llm.requests[1]["messages"][-1]["role"] == "tool"

    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["status"] == "completed" and run["steps"] == 7 and run["tool_calls"] == 7
    assert run["prompt_tokens"] == 650
    assert run["messages"][-1]["content"].startswith("Готово")
    tool_results = [m for m in run["messages"] if m["role"] == "tool"]
    assert all(not m["is_error"] for m in tool_results), [m["content"] for m in tool_results if m["is_error"]]

    async with get_sessionmaker()() as session:
        course = await session.get(Course, uuid.UUID(state["course"]))
        lesson = await session.get(Lesson, uuid.UUID(state["lesson"]))
        assert course.organization_id == uuid.UUID(org.id) and lesson.status == "published"
        assignment = await session.scalar(
            select(Assignment).where(Assignment.employee_id == uuid.UUID(emp["id"]))
        )
        assert assignment is not None and assignment.course_id == course.id
        audit = list(await session.scalars(select(AuditRecord).where(AuditRecord.action == "course.created")))
        assert audit[0].request_id.startswith("ai-") and str(audit[0].actor_user_id) != ""

    detail = (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).json()
    assert detail["title"].startswith("Сделай курс") and detail["active_run"] is None
    assert detail["messages"][1]["tool_calls"][0]["arguments"]["method"] == "GET"
    listed = (await client.get("/api/v1/ai/conversations", headers=org.h)).json()
    assert listed["total"] == 1 and listed["items"][0]["last_run_status"] == "completed"
    assert {e.event_type for e in await events()} >= {
        "ai.request_submitted",
        "ai.run_completed",
        "assignment.created",
    }


async def test_agent_proposes_and_approves_atomic_project_task_plan(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    project_resp = await client.post("/api/v1/projects", headers=org.h, json={"name": "Onboarding"})
    assert project_resp.status_code == 201, project_resp.text
    project = project_resp.json()
    employee, _ = await org.employee("project-owner@example.com")
    assert (
        await client.put(f"/api/v1/projects/{project['id']}/members/{employee['id']}", headers=org.h, json={})
    ).status_code == 200
    conversation = await start_conversation(client, org.h, permission_mode="auto")
    context = {"kind": "project_tasks", "project_id": project["id"]}
    posted = await send(
        client, org.h, conversation["id"], "Разложи онбординг на задачи", page_context=context
    )
    assert posted.status_code == 202, posted.text
    run_id = posted.json()["run"]["id"]
    proposal = {
        "project_id": project["id"],
        "warnings": ["Сроки не заданы"],
        "tasks": [
            {
                "title": "Подготовить план",
                "description": "Описать этапы",
                "acceptance_criteria": ["План согласован"],
                "status": "ready",
                "due_at": None,
                "assignee_ids": [employee["id"]],
                "depends_on": [],
            },
            {
                "title": "Провести онбординг",
                "description": None,
                "acceptance_criteria": ["Сотрудник прошёл вводную"],
                "status": "backlog",
                "due_at": None,
                "assignee_ids": [],
                "depends_on": [0],
            },
        ],
    }
    assert await run_agent(app, ScriptedLLM(tools(call("propose_project_tasks", **proposal)))) == [
        uuid.UUID(run_id)
    ]
    pending = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert pending["status"] == "awaiting_confirmation"
    assert pending["pending_action"]["kind"] == "task_plan"
    assert (await client.get(f"/api/v1/projects/{project['id']}/tasks", headers=org.h)).json() == []

    confirmed = await client.post(f"/api/v1/ai/runs/{run_id}/confirm", headers=org.h, json={"approve": True})
    assert confirmed.status_code == 200, confirmed.text
    async with get_sessionmaker()() as session:
        run = await session.get(AIRun, uuid.UUID(run_id))
        assert run is not None
        # Approval creates the actual tasks before the queued model continuation runs.
        created = list(
            await session.scalars(
                select(ProjectTask).where(ProjectTask.project_id == uuid.UUID(project["id"]))
            )
        )
        assert len(created) == 2
        first = next(task for task in created if task.title == "Подготовить план")
        second = next(task for task in created if task.title == "Провести онбординг")
        assert first.acceptance_criteria == ["План согласован"]
        assert await session.scalar(
            select(ProjectTaskDependency.id).where(
                ProjectTaskDependency.task_id == second.id,
                ProjectTaskDependency.depends_on_task_id == first.id,
            )
        )
        assert await session.scalar(
            select(ProjectTaskAssignee.id).where(
                ProjectTaskAssignee.task_id == first.id,
                ProjectTaskAssignee.user_id == uuid.UUID(employee["id"]),
            )
        )
        action = await session.scalar(select(AIAction).where(AIAction.run_id == uuid.UUID(run_id)))
        assert action is not None and action.reversibility == "reversible"


async def test_agent_task_proposal_requires_matching_managed_project_context(
    client: AsyncTestClient[Any], app: Any
) -> None:
    org = await register(client)
    project = (await client.post("/api/v1/projects", headers=org.h, json={"name": "Scoped"})).json()
    conversation = await start_conversation(client, org.h, permission_mode="auto")
    posted = await send(
        client,
        org.h,
        conversation["id"],
        "Create tasks",
        page_context={"kind": "project_tasks", "project_id": str(uuid.uuid4())},
    )
    assert posted.status_code == 404, posted.text
    async with get_sessionmaker()() as session:
        assert not await session.scalar(
            select(ProjectTask.id).where(ProjectTask.project_id == uuid.UUID(project["id"]))
        )


async def test_destructive_actions_need_confirmation(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    victim = await org.invite("victim@example.com")
    conv = await start_conversation(client, org.h)
    delete = api("DELETE", f"/employees/{victim['id']}")
    peek = api("GET", f"/employees/{victim['id']}")

    run_id = await send(client, org.h, conv["id"], "Удали сотрудника victim")
    run_id = run_id.json()["run"]["id"]
    llm = ScriptedLLM(tools(peek, delete), lambda m: say(json.loads(m[-1]["content"])["status"]))
    await run_agent(app, llm)
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["status"] == "awaiting_confirmation"
    assert run["pending_action"]["method"] == "DELETE" and victim["id"] in run["pending_action"]["path"]
    assert run["pending_action"]["description"] == "Удаление сотрудника Emp victim (victim@example.com)"
    assert run["pending_action"]["reversible"] is False
    assert [m["role"] for m in run["messages"]] == ["user", "assistant", "tool"]  # GET ran, DELETE waits
    assert await events("ai.confirmation_required")

    declined = await client.post(
        f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": False, "comment": "не надо"}, headers=org.h
    )
    assert declined.json()["status"] == "queued"
    await run_agent(app, llm)
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["status"] == "completed" and run["messages"][-1]["content"] == "declined_by_user"
    assert (await client.get(f"/api/v1/employees/{victim['id']}", headers=org.h)).status_code == 200
    again = await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=org.h)
    assert again.status_code == 409

    # approve this time
    run_id = (await send(client, org.h, conv["id"], "Всё-таки удали")).json()["run"]["id"]
    delete2 = api("DELETE", f"/employees/{victim['id']}")
    llm = ScriptedLLM(tools(delete2), say("Удалён."))
    await run_agent(app, llm)
    await client.post(f"/api/v1/ai/runs/{run_id}/confirm", json={"approve": True}, headers=org.h)
    await run_agent(app, llm)
    assert (await client.get(f"/api/v1/employees/{victim['id']}", headers=org.h)).status_code == 404

    # cancelling while waiting closes the pending tool call so the next request starts clean
    other = await org.invite("other@example.com")
    run_id = (await send(client, org.h, conv["id"], "Удали other")).json()["run"]["id"]
    await run_agent(app, ScriptedLLM(tools(api("DELETE", f"/employees/{other['id']}"))))
    cancelled = await client.post(f"/api/v1/ai/runs/{run_id}/cancel", headers=org.h)
    assert cancelled.json()["status"] == "cancelled"
    last = (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).json()["messages"][-1]
    assert last["role"] == "tool" and "not_executed" in last["content"]
    assert (await client.get(f"/api/v1/employees/{other['id']}", headers=org.h)).status_code == 200
    follow = await send(client, org.h, conv["id"], "ладно, ничего")
    assert follow.status_code == 202
    llm = ScriptedLLM(say("Ок"))
    await run_agent(app, llm)
    roles = [m["role"] for m in llm.requests[0]["messages"]]
    assert roles[-3:] == ["assistant", "tool", "user"]  # history stays a valid tool-calling transcript


async def test_question_form_pauses_and_resumes(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    other = await register(client, "Other")
    conv = await start_conversation(client, org.h)
    run_id = (await send(client, org.h, conv["id"], "Создай документ")).json()["run"]["id"]
    question = call("ask_user", question="Что создать?", options=["Пустой документ", "Шаблон"])
    llm = ScriptedLLM(tools(question), say("Ответ получен"))
    await run_agent(app, llm)
    url = f"/api/v1/ai/runs/{run_id}"
    run = (await client.get(url, headers=org.h)).json()
    assert run["status"] == "awaiting_confirmation"
    assert run["pending_action"]["kind"] == "question"
    answer = {"tool_call_id": question.id, "option": "Шаблон", "text": "Для новичков"}
    assert (await client.post(url + "/answer", json=answer, headers=other.h)).status_code == 404
    assert (await client.post(url + "/confirm", json={"approve": True}, headers=org.h)).status_code == 409
    assert (
        await client.post(url + "/answer", json={"tool_call_id": question.id}, headers=org.h)
    ).status_code == 422
    assert (
        await client.post(url + "/answer", json={**answer, "option": "Invalid"}, headers=org.h)
    ).status_code == 422
    assert (await client.post(url + "/answer", json=answer, headers=org.h)).json()["status"] == "queued"
    assert (await client.post(url + "/answer", json=answer, headers=org.h)).status_code == 409
    await run_agent(app, llm)
    result = (await client.get(url, headers=org.h)).json()
    assert result["status"] == "completed" and result["tool_calls"] == 1
    tool = next(m for m in llm.requests[-1]["messages"] if m["role"] == "tool")
    assert json.loads(tool["content"])["text"] == "Для новичков"

    run_id = (await send(client, org.h, conv["id"], "Ещё вопрос")).json()["run"]["id"]
    question = call("ask_user", question="Что добавить?")
    await run_agent(app, ScriptedLLM(tools(question)))
    url = f"/api/v1/ai/runs/{run_id}"
    assert (await client.get(url, headers=org.h)).json()["pending_action"]["options"] == []
    assert (
        await client.post(
            url + "/answer", json={"tool_call_id": question.id, "text": "Свой ответ"}, headers=org.h
        )
    ).status_code == 200
    await run_agent(app, ScriptedLLM(say("Готово")))

    run_id = (await send(client, org.h, conv["id"], "Отменим вопрос")).json()["run"]["id"]
    question = call("ask_user", question="Продолжать?")
    await run_agent(app, ScriptedLLM(tools(question)))
    url = f"/api/v1/ai/runs/{run_id}"
    assert (await client.post(url + "/cancel", headers=org.h)).json()["status"] == "cancelled"
    assert (
        await client.post(url + "/answer", json={"tool_call_id": question.id, "text": "Да"}, headers=org.h)
    ).status_code == 409


async def test_agent_cannot_escape_the_users_rights(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    other = await register(client, "Other Org")
    foreign = await other.department("Secret")
    emp, eh = await org.employee("plain@example.com")
    assert (await client.get("/api/v1/ai/models", headers=eh)).status_code == 200
    assert (await client.get("/api/v1/ai/chat/quota", headers=eh)).json()["quota"] is None
    mine = await start_conversation(client, eh, permission_mode="auto")
    assert (await send(client, eh, mine["id"], "Создай отдел Hack")).status_code == 202
    assert (await client.get("/api/v1/ai/chat/quota", headers=eh)).json()["quota"] is None
    llm = ScriptedLLM(tools(api("POST", "/departments", body={"name": "Hack"})), say("Нет прав"))
    await run_agent(app, llm)
    assert "employee" in llm.requests[0]["messages"][0]["content"]
    denied = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert json.loads(denied[0]["content"])["status"] == 403  # the employee's agent has the employee's rights
    assert (await client.get(f"/api/v1/ai/conversations/{mine['id']}", headers=org.h)).status_code == 404

    conv = await start_conversation(client, org.h, permission_mode="auto")
    assert (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=other.h)).status_code == 404
    await send(client, org.h, conv["id"], "Попробуй")
    llm = ScriptedLLM(
        tools(
            api("GET", f"/departments/{foreign['id']}"),
            api("POST", "/auth/register", body={}),
            api("GET", "/ai/conversations"),
            api("GET", "https://evil.example/x"),
            call("read_url", url="http://127.0.0.1/"),
            call("read_attachment", attachment_id=str(uuid.uuid4())),
            call("nope"),
        ),
        say("Не получилось"),
    )
    await run_agent(app, llm)
    results = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert json.loads(results[0]["content"])["status"] == 404  # tenant isolation applies to the agent too
    assert all("error" in json.loads(r["content"]) for r in results[1:])
    assert "publicly reachable" in json.loads(results[4]["content"])["error"]

    # the requester is blocked -> the run stops before calling the model again
    await send(client, org.h, conv["id"], "Ещё раз")
    async with get_sessionmaker()() as session:
        admin = await session.scalar(
            select(User).where(User.organization_id == uuid.UUID(org.id), User.role_code == "admin")
        )
        admin.status = UserStatus.blocked
        await session.commit()
    llm = ScriptedLLM()
    await run_agent(app, llm)
    assert llm.requests == []
    async with get_sessionmaker()() as session:
        statuses = list(await session.scalars(select(AIRun.status).order_by(AIRun.created_at)))
    assert statuses[-1] == AIRunStatus.failed


async def test_provider_error_and_not_configured(
    client: AsyncTestClient[Any], app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h)
    run_id = (await send(client, org.h, conv["id"], "Привет")).json()["run"]["id"]
    await run_agent(app, FailingLLM())
    run = (await client.get(f"/api/v1/ai/runs/{run_id}", headers=org.h)).json()
    assert run["status"] == "failed"
    assert run["error"] == "Сервис ИИ временно недоступен. Попробуйте ещё раз."
    assert "bad gateway" not in json.dumps(run, ensure_ascii=False)
    assert run["messages"][-1]["is_error"] and run["messages"][-1]["role"] == "assistant"
    assert await events("ai.run_failed")

    monkeypatch.setattr(get_settings(), "ai_api_key", "")
    r = await send(client, org.h, conv["id"], "Привет")
    assert r.status_code == 503 and r.json()["code"] == "AI_NOT_CONFIGURED"


# ------------------------------------------------------------------ attachments


def _zip(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
DOCX = _zip(
    {
        "word/document.xml": f"<w:document {W}><w:body><w:p><w:r><w:t>Регламент продаж</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Шаг</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Звонок</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    }
)
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
XLSX = _zip(
    {
        "xl/workbook.xml": f'<workbook {S} {R}><sheets><sheet name="Сотрудники" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/sharedStrings.xml": f"<sst {S}><si><t>email</t></si><si><t>ivan@example.com</t></si></sst>",
        "xl/worksheets/sheet1.xml": f'<worksheet {S}><sheetData><row><c t="s"><v>0</v></c><c><v>42</v></c></row>'
        '<row><c t="s"><v>1</v></c><c t="inlineStr"><is><t>Иван</t></is></c></row></sheetData></worksheet>',
    }
)
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
PPTX = _zip(
    {
        "ppt/presentation.xml": "<p:presentation xmlns:p='x'/>",
        "ppt/slides/slide2.xml": f"<sld {A}><a:p><a:r><a:t>Второй слайд</a:t></a:r></a:p></sld>",
        "ppt/slides/slide1.xml": f"<sld {A}><a:p><a:r><a:t>Первый слайд</a:t></a:r></a:p></sld>",
    }
)
ODT = _zip(
    {
        "mimetype": "application/vnd.oasis.opendocument.text",
        "content.xml": '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><office:body><office:text>'
        "<text:h>Заголовок</text:h><text:p>Абзац<text:s/>текста</text:p></office:text></office:body></office:document-content>",
    }
)


def make_pdf(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def test_document_text_extraction() -> None:
    cases = {
        "a.docx": (DOCX, "docx", ["Регламент продаж", "Шаг | Звонок"]),
        "b.xlsx": (XLSX, "xlsx", ["## Sheet: Сотрудники", "email\t42", "ivan@example.com\tИван"]),
        "c.pptx": (PPTX, "pptx", ["## Slide 1\nПервый слайд\n## Slide 2\nВторой слайд"]),
        "d.odt": (ODT, "odt", ["Заголовок\nАбзац текста"]),
        "e.pdf": (make_pdf("Hello PDF"), "pdf", ["Hello PDF"]),
        "f.md": ("# Title\nтекст".encode(), "txt", ["# Title"]),
        "g.rtf": (rb"{\rtf1\ansi Hello \b RTF\b0\par world}", "rtf", ["Hello RTF", "world"]),
    }
    for name, (content, fmt, needles) in cases.items():
        detected = detect(name, content)
        assert detected.kind == "document" and detected.file_format == fmt, name
        text, note = extract_text_sync(fmt, content)
        for needle in needles:
            assert needle in text, (name, text)
        assert note is None, (name, note)
    assert detect("x.png", PNG).kind == "image"
    broken, note = extract_text_sync("docx", b"PK\x03\x04garbage")
    assert broken == "" and note.startswith("Text extraction failed")


async def test_attachments_flow(client: AsyncTestClient[Any], app: Any) -> None:
    org = await register(client)
    lesson = (await client.post("/api/v1/lessons", json={"title": "Draft"}, headers=org.h)).json()
    conv = await start_conversation(client, org.h, model="glm-5.3", permission_mode="auto")

    no_images = await send(
        client, org.h, conv["id"], "что на картинке?", files=[("files", ("pic.png", PNG, "image/png"))]
    )
    assert (
        no_images.status_code == 422
        and no_images.json()["errors"][0]["code"] == "MODEL_DOES_NOT_SUPPORT_IMAGES"
    )
    legacy = await send(
        client,
        org.h,
        conv["id"],
        "doc",
        files=[("files", ("old.doc", b"\xd0\xcf\x11\xe0" + b"\0" * 32, "application/msword"))],
    )
    assert legacy.json()["errors"][0]["code"] == "UNSUPPORTED_FILE_FORMAT"

    big = "x" * 50_000
    posted = await send(
        client,
        org.h,
        conv["id"],
        "Сделай урок по документам и вставь картинку",
        model=VISION_MODEL,
        files=[
            ("files", ("pic.png", PNG, "image/png")),
            ("files", ("rules.docx", DOCX, "application/octet-stream")),
            ("files", ("staff.xlsx", XLSX, "application/octet-stream")),
            ("files", ("big.txt", big.encode(), "text/plain")),
        ],
    )
    assert posted.status_code == 202, posted.text
    attachments = {a["filename"]: a for a in posted.json()["message"]["attachments"]}
    assert attachments["pic.png"]["kind"] == "image" and attachments["rules.docx"]["file_format"] == "docx"
    assert (await client.get(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).json()[
        "model"
    ] == VISION_MODEL
    download = await client.get(attachments["rules.docx"]["url"], headers=org.h)
    assert download.status_code == 200 and download.content == DOCX
    assert (
        await client.get(attachments["rules.docx"]["url"], headers=(await register(client, "Stranger Org")).h)
    ).status_code == 404

    seen: dict[str, Any] = {}

    def inspect_and_act(messages: list[dict[str, Any]]) -> LLMResult:
        user = messages[-1]
        seen["parts"] = user["content"]
        return tools(
            call(
                "upload_attachment",
                attachment_id=attachments["pic.png"]["id"],
                path=f"/lessons/{lesson['id']}/images",
            ),
            call("read_attachment", attachment_id=attachments["big.txt"]["id"], offset=40_000, limit=5_000),
        )

    def add_image_block(messages: list[dict[str, Any]]) -> LLMResult:
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        seen["read"] = results[1]
        asset_id = results[0]["body"]["id"]
        return tools(
            api(
                "POST",
                f"/lessons/{lesson['id']}/blocks",
                body={"type": "image", "payload": {"asset_id": asset_id}},
            )
        )

    llm = ScriptedLLM(inspect_and_act, add_image_block, say("Картинка добавлена"))
    await run_agent(app, llm)
    parts = seen["parts"]
    assert parts[1]["type"] == "image_url" and parts[1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
    text = parts[0]["text"]
    assert "Регламент продаж" in text
    assert "ivan@example.com" not in text and "Иван" not in text
    assert re.search(r"\[EMAIL_\d+\]\t\[PERSON_\d+(?:\.\w+)?\]", text), text
    assert "Use read_attachment with offset=40000" in text
    assert (
        seen["read"]["offset"] == 40_000
        and len(seen["read"]["text"]) == 5_000
        and seen["read"]["next_offset"] == 45_000
    )

    version = (await client.get(f"/api/v1/lessons/{lesson['id']}/versions/1", headers=org.h)).json()
    assert version["blocks"][0]["type"] == "image"

    # on the next turn older attachments become references, images are not re-sent
    await send(client, org.h, conv["id"], "спасибо")
    llm = ScriptedLLM(say("пожалуйста"))
    await run_agent(app, llm)
    first_user = next(m for m in llm.requests[0]["messages"] if m["role"] == "user")
    assert isinstance(first_user["content"], str) and "read_attachment" in first_user["content"]

    assert (await client.delete(f"/api/v1/ai/conversations/{conv['id']}", headers=org.h)).status_code == 204
    assert (await client.get(attachments["rules.docx"]["url"], headers=org.h)).status_code == 404


@pytest.mark.parametrize("length", [20_001, 25_000, 100_000])
async def test_prompt_longer_than_20k_chars_is_accepted(
    client: AsyncTestClient[Any], app: Any, length: int
) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    prompt = ("Составь план обучения. " * (length // 22 + 1))[:length]
    posted = await send(client, org.h, conv["id"], prompt)
    assert posted.status_code == 202, posted.text[:500]
    assert posted.json()["message"]["content"] == prompt
    llm = ScriptedLLM(say("Готово"))
    assert len(await run_agent(app, llm)) == 1


async def test_empty_prompt_without_files_is_still_rejected(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    for empty in ("", "   "):
        rejected = await send(client, org.h, conv["id"], empty)
        assert rejected.status_code == 422, rejected.text


async def test_prompt_longer_than_20k_chars_is_accepted_with_files(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    conv = await start_conversation(client, org.h, permission_mode="auto")
    prompt = ("Составь план обучения. " * 1200)[:25_000]
    posted = await send(
        client, org.h, conv["id"], prompt, files=[("files", ("notes.txt", b"short notes", "text/plain"))]
    )
    assert posted.status_code == 202, posted.text[:500]
    assert posted.json()["message"]["content"] == prompt
