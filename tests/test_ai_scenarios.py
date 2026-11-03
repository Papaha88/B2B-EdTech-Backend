"""Assistant scenarios (docs/AGENTS.md §21): contract, scoping and acceptance checks.

LLM is scripted; the database is real. The agent modules open their own DB
sessions, so ``_patch_db`` points them all at the test session (commit →
flush) and the test transaction is rolled back at the end.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.ai import agent as agent_module
from app.ai.client import StreamResult
from app.ai.preflight import prepare_scenario
from app.ai.scenarios import (
    ADMIN_ACTIONS,
    SCENARIO_INFO,
    ActionType,
    GeneratedBlockType,
    ScenarioContext,
    ScenarioRequestError,
    validate_request,
)
from app.api.errors import AuthorizationError, ConflictError, NotFoundError, ValidationError
from app.assignments.models import Assignment, Attempt
from app.infrastructure.config import Settings
from app.lessons.models import Block, LessonVersion
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.users.models import User


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class _SessionProxy:
    """The test session, but ``commit`` only flushes (keeps test isolation)."""

    def __init__(self, session):
        self._s = session

    async def commit(self):
        await self._s.flush()

    def __getattr__(self, name):
        return getattr(self._s, name)


class _SharedFactory:
    def __init__(self, session):
        self._proxy = _SessionProxy(session)

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._proxy

    async def __aexit__(self, *exc):
        return False


def _patch_db(monkeypatch, session) -> None:
    factory = _SharedFactory(session)
    from app.ai import editor, qa, runners, service, tools
    from app.ai.rag import indexer

    for module in (agent_module, editor, indexer, qa, runners, service, tools):
        monkeypatch.setattr(module, "get_session_factory", lambda: factory)


class ScriptedClient:
    """Replays scripted replies; a reply is a text or ``{"tool_calls": [...]}``."""

    def __init__(self, replies: list[Any]):
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def chat_stream_tokens(self, messages, tools, **kwargs):
        self.calls.append({"messages": json.loads(json.dumps(messages, default=str)), "tools": tools})
        reply = self.replies.pop(0) if self.replies else "ok"
        if isinstance(reply, dict):
            yield "done", StreamResult(content="", tool_calls=reply["tool_calls"], usage_tokens=5)
        else:
            yield "content", reply
            yield "done", StreamResult(content=reply, tool_calls=[], usage_tokens=5)


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None, ai_api_key=SecretStr("test-key"), ai_rag_min_score=0.05, **overrides
    )


async def _run(monkeypatch, session, *, user, ctx, prompt, replies, client=None, **settings_overrides):
    _patch_db(monkeypatch, session)
    client = client or ScriptedClient(replies)
    settings = _settings(**settings_overrides)
    monkeypatch.setattr(agent_module, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_module, "AIClient", lambda **kw: client)

    async def resolve(*, organization_id, requested=None):
        return "gpt-6-luna"

    monkeypatch.setattr(agent_module, "resolve_model", resolve)
    events = [
        e
        async for e in agent_module.run_agent_streaming(
            organization_id=user.organization_id,
            actor_id=user.id,
            prompt=prompt,
            context=ctx,
        )
    ]
    return events, client


def _events(events, name):
    return [json.loads(e["data"]) for e in events if e["event"] == name]


def _done(events):
    done = _events(events, "done")
    assert done, f"no done event: {[e['event'] for e in events]} {_events(events, 'error')}"
    return done[0]


async def _employee(session, organization, name="Emp"):
    user = User(
        organization_id=organization.id,
        email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@test.local",
        first_name=name,
        last_name="Worker",
        status="active",
        role_code="employee",
    )
    session.add(user)
    await session.flush()
    return user


async def _lesson(session, organization, admin, title="Fire safety", texts=None, question=True):
    texts = texts or ["<p>Fire exits are marked with green signs.</p><ul><li>Never block them</li></ul>"]
    lesson = await create_lesson(
        session, organization_id=organization.id, actor_id=admin.id, title=title
    )
    await session.flush()
    for html in texts:
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="text", payload={"content": html},
        )
    await add_block(
        session, organization_id=organization.id, actor_id=admin.id,
        lesson_id=lesson.id, block_type="definition_card",
        payload={"term": "Evacuation", "definition": "Organized leaving of a building"},
    )
    if question:
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id,
            lesson_id=lesson.id, block_type="question_single",
            payload={
                "prompt": "SECRET-QUESTION which sign?",
                "options": {"a": "SECRET-RIGHT-OPTION", "b": "wrong"},
                "correct_option_key": "a",
            },
        )
    version = await publish_lesson(
        session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
    )
    return lesson, version


async def _assign(session, organization, admin, employee, lesson, version, *,
                  due_at=None, required=True, status="assigned"):
    a = Assignment(
        organization_id=organization.id, employee_id=employee.id, lesson_id=lesson.id,
        lesson_version_id=version.id, assigned_by=admin.id, due_at=due_at,
        is_required=required, status=status,
    )
    session.add(a)
    await session.flush()
    return a


def _prep_kwargs(**over):
    base = dict(
        action_type=ActionType.AGENT, prompt="hi", lesson_id=None, block_id=None,
        block_type=None, conversation_id=None, model=None,
    )
    base.update(over)
    return base


# --------------------------------------------------------------------------
# Contract (no DB)
# --------------------------------------------------------------------------


def _validate(action, **kw):
    args = dict(prompt=None, lesson_id=None, block_id=None, block_type=None, conversation_id=None)
    args.update(kw)
    validate_request(action_type=action, **args)


class TestContract:
    def test_every_action_type_is_described(self):
        assert set(SCENARIO_INFO) == set(ActionType)
        for action, info in SCENARIO_INFO.items():
            assert (info["audience"] == "admin") == (action in ADMIN_ACTIONS)

    def test_generated_block_types_cover_question_and_definition(self):
        assert {t.value for t in GeneratedBlockType} == {
            "text", "question_single", "definition_card",
        }

    def test_matrix_of_required_fields(self):
        lid, bid = uuid.uuid4(), uuid.uuid4()
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.AGENT)
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.LESSON_QA)
        _validate(ActionType.LESSON_QA, prompt="q")  # lesson_id is optional
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.LESSON_SUMMARY)
        _validate(ActionType.LESSON_SUMMARY, lesson_id=lid)
        _validate(ActionType.RECOMMEND)  # nothing required
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.PRACTICE)
        _validate(ActionType.PRACTICE, lesson_id=lid)
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.PRACTICE, conversation_id=uuid.uuid4())  # answer needed
        _validate(ActionType.PRACTICE, conversation_id=uuid.uuid4(), prompt="my answer")
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.IMPROVE_TEXT, lesson_id=lid)
        _validate(ActionType.SHORTEN_TEXT, lesson_id=lid, block_id=bid)
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.GENERATE_BLOCK, lesson_id=lid, prompt="topic")  # no block_type
        _validate(
            ActionType.GENERATE_BLOCK, lesson_id=lid, prompt="topic",
            block_type=GeneratedBlockType.QUESTION_SINGLE,
        )
        _validate(ActionType.ANALYTICS_QA, prompt="who lags?")

    def test_block_type_and_conversation_only_where_supported(self):
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.AGENT, prompt="x", block_type=GeneratedBlockType.TEXT)
        with pytest.raises(ScenarioRequestError):
            _validate(ActionType.RECOMMEND, conversation_id=uuid.uuid4())

    def test_rejected_field_is_reported(self):
        with pytest.raises(ScenarioRequestError) as exc:
            _validate(ActionType.GENERATE_BLOCK, lesson_id=uuid.uuid4(), prompt="t")
        assert exc.value.field == "block_type"


class TestPureHelpers:
    def test_bullets_bounds(self):
        from app.ai.runners import validate_bullets

        six = {"bullets": [f"- point {i}" for i in range(6)]}
        assert validate_bullets(six) == [f"point {i}" for i in range(6)]
        assert len(validate_bullets({"bullets": [f"p{i}" for i in range(12)]})) == 7
        with pytest.raises(ValueError):
            validate_bullets({"bullets": ["a", "b", "c", "d"]})
        with pytest.raises(ValueError):
            validate_bullets({"bullets": ["a", "b", "c", "d", "  ", ""]})
        with pytest.raises(ValueError):
            validate_bullets(["not", "an", "object"])

    def test_questions_must_be_exactly_three(self):
        from app.ai.runners import validate_questions

        assert validate_questions({"questions": ["a?", "b?", "c?", "d?"]}) == ["a?", "b?", "c?"]
        with pytest.raises(ValueError):
            validate_questions({"questions": ["a?", "b?"]})

    def test_quiz_question_has_four_options_and_keeps_the_right_one(self):
        from app.ai.runners import _question_validator

        for _ in range(20):  # shuffled: the key must follow the right option
            payload = _question_validator(
                {"prompt": "Capital of France?", "options": ["Paris", "Rome", "Oslo", "Bern"],
                 "correct_index": 0}
            )
            assert list(payload["options"]) == ["a", "b", "c", "d"]
            assert payload["options"][payload["correct_option_key"]] == "Paris"
        with pytest.raises(ValueError):
            _question_validator({"prompt": "q", "options": ["a", "b", "c"], "correct_index": 0})
        with pytest.raises(ValueError):
            _question_validator({"prompt": "q", "options": ["a", "a", "b", "c"], "correct_index": 0})
        with pytest.raises(ValueError):
            _question_validator({"prompt": "q", "options": ["a", "b", "c", "d"], "correct_index": 4})

    def test_parse_json_tolerates_fences_and_chatter(self):
        from app.ai.runtime import parse_json

        assert parse_json('{"a": 1}') == {"a": 1}
        assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
        assert parse_json('Sure! {"a": [1, 2]} hope it helps') == {"a": [1, 2]}
        assert parse_json('[{"a": 1}]') == [{"a": 1}]
        with pytest.raises(ValueError):
            parse_json("no json here")

    def test_recommendation_order_deadline_first_and_no_completed(self):
        from app.ai.learner import AssignedLesson, rank_recommendations

        now = datetime(2026, 10, 23, tzinfo=timezone.utc)

        def item(title, due_days, *, required=True, status="assigned", age=0):
            return AssignedLesson(
                assignment_id=uuid.uuid4(), lesson_id=uuid.uuid4(), version_id=uuid.uuid4(),
                title=title, status=status,
                due_at=None if due_days is None else now + timedelta(days=due_days),
                is_required=required, created_at=now - timedelta(days=age),
            )

        items = [
            item("no-deadline", None),
            item("soon", 2),
            item("overdue", -3),
            item("later", 20),
            item("done", -9, status="completed"),
            item("soon-started", 2, status="in_progress"),
        ]
        ranked = rank_recommendations(items, now=now, limit=10)
        assert [r.title for r in ranked] == [
            "overdue", "soon-started", "soon", "later", "no-deadline",
        ]
        assert [r.title for r in rank_recommendations(items, now=now, limit=2)] == [
            "overdue", "soon-started",
        ]
        assert ranked[0].is_overdue(now)

    def test_html_to_text(self):
        from app.ai.learner import html_to_text

        text = html_to_text("<p>Hello &amp; <strong>welcome</strong></p><ul><li>one</li><li>two</li></ul>")
        assert text == "Hello & welcome\n\n- one\n- two"


# --------------------------------------------------------------------------
# Preflight (authorization and scoping)
# --------------------------------------------------------------------------


class TestPreflight:
    async def test_employee_cannot_run_admin_actions(self, session, organization, admin):
        emp = await _employee(session, organization)
        for action in ADMIN_ACTIONS:
            with pytest.raises(AuthorizationError):
                await prepare_scenario(
                    session, user=emp, **_prep_kwargs(action_type=action, prompt="x")
                )

    async def test_employee_cannot_choose_model(self, session, organization, admin):
        emp = await _employee(session, organization)
        with pytest.raises(ValidationError):
            await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(action_type=ActionType.RECOMMEND, model="glm-5.3"),
            )

    async def test_missing_fields_are_422(self, session, organization, admin):
        with pytest.raises(ValidationError) as exc:
            await prepare_scenario(session, user=admin, **_prep_kwargs(prompt=None))
        assert exc.value.errors[0]["field"] == "prompt"

    async def test_employee_lessons_must_be_assigned(self, session, organization, admin):
        emp = await _employee(session, organization)
        other = await _employee(session, organization, "Other")
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, other, lesson, version)
        for action in (ActionType.LESSON_SUMMARY, ActionType.PRACTICE):
            with pytest.raises(NotFoundError):
                await prepare_scenario(
                    session, user=emp,
                    **_prep_kwargs(action_type=action, prompt=None, lesson_id=lesson.id),
                )
        with pytest.raises(NotFoundError):
            await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(action_type=ActionType.LESSON_QA, lesson_id=lesson.id),
            )

    async def test_revoked_assignment_is_out_of_scope(self, session, organization, admin):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version, status="revoked")
        with pytest.raises(NotFoundError):
            await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(action_type=ActionType.LESSON_SUMMARY, prompt=None, lesson_id=lesson.id),
            )

    async def test_editor_rejects_other_tenant_lesson_and_non_text_block(
        self, session, organization, other_organization, admin
    ):
        other_admin = User(
            organization_id=other_organization.id, email="oa@test.local", first_name="O",
            last_name="A", status="active", role_code="admin",
        )
        session.add(other_admin)
        await session.flush()
        foreign, _ = await _lesson(session, other_organization, other_admin)
        with pytest.raises(NotFoundError):
            await prepare_scenario(
                session, user=admin,
                **_prep_kwargs(
                    action_type=ActionType.GENERATE_BLOCK, prompt="topic", lesson_id=foreign.id,
                    block_type=GeneratedBlockType.TEXT,
                ),
            )

        lesson, version = await _lesson(session, organization, admin)
        definition = (
            await session.execute(
                select(Block).where(
                    Block.lesson_version_id == version.id, Block.type == "definition_card"
                )
            )
        ).scalar_one()
        with pytest.raises(ValidationError):
            await prepare_scenario(
                session, user=admin,
                **_prep_kwargs(
                    action_type=ActionType.IMPROVE_TEXT, prompt=None, lesson_id=lesson.id,
                    block_id=definition.id,
                ),
            )


# --------------------------------------------------------------------------
# Learner scenarios
# --------------------------------------------------------------------------


class TestSummary:
    async def _setup(self, session, organization, admin):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.LESSON_SUMMARY, prompt=None, lesson_id=lesson.id),
        )
        return emp, lesson, ctx

    async def test_six_bullets_and_no_test_answers_sent_to_model(
        self, monkeypatch, session, organization, admin
    ):
        emp, lesson, ctx = await self._setup(session, organization, admin)
        reply = json.dumps({"bullets": [f"Point {i}" for i in range(6)]})
        events, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[reply]
        )
        done = _done(events)
        assert done["action_type"] == "lesson_summary"
        assert len(done["result"]["bullets"]) == 6
        lines = [l for l in done["summary"].splitlines() if l.startswith("- ")]
        assert 5 <= len(lines) <= 7
        sent = json.dumps(client.calls[0]["messages"])
        assert "Fire exits are marked" in sent
        assert "SECRET-QUESTION" not in sent and "SECRET-RIGHT-OPTION" not in sent

    async def test_too_many_bullets_are_trimmed_to_seven(
        self, monkeypatch, session, organization, admin
    ):
        emp, _lesson_, ctx = await self._setup(session, organization, admin)
        reply = json.dumps({"bullets": [f"P{i}" for i in range(10)]})
        events, _ = await _run(monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[reply])
        assert len(_done(events)["result"]["bullets"]) == 7

    async def test_too_few_bullets_are_retried_then_fail(
        self, monkeypatch, session, organization, admin
    ):
        emp, _lesson_, ctx = await self._setup(session, organization, admin)
        few = json.dumps({"bullets": ["a", "b", "c"]})
        good = json.dumps({"bullets": list("abcde")})
        events, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[few, good]
        )
        assert len(_done(events)["result"]["bullets"]) == 5
        assert len(client.calls) == 2

        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[few, few]
        )
        assert _events(events, "error") and not _events(events, "done")


class TestPractice:
    async def test_three_questions_in_turn_with_comment_each(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        attempts_before = (await session.execute(select(func.count()).select_from(Attempt))).scalar_one()

        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.PRACTICE, prompt=None, lesson_id=lesson.id),
        )
        questions = json.dumps({"questions": ["Q-one?", "Q-two?", "Q-three?"]})
        events, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[questions]
        )
        done = _done(events)
        assert "Вопрос 1 из 3: Q-one?" in done["summary"]
        assert done["result"] == {
            "total": 3, "answered": 0, "finished": False, "step": 1, "question": "Q-one?",
        }
        conversation_id = uuid.UUID(done["conversation_id"])
        assert "SECRET-QUESTION" not in json.dumps(client.calls[0]["messages"])

        expected_next = ["Вопрос 2 из 3: Q-two?", "Вопрос 3 из 3: Q-three?", "Тренировка завершена"]
        for i, expected in enumerate(expected_next):
            ctx = await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(
                    action_type=ActionType.PRACTICE, prompt=f"answer {i}",
                    conversation_id=conversation_id,
                ),
            )
            events, client = await _run(
                monkeypatch, session, user=emp, ctx=ctx, prompt=f"answer {i}",
                replies=[f"Comment {i}."],
            )
            done = _done(events)
            assert done["summary"].startswith(f"Comment {i}.")
            assert expected in done["summary"]
            # the comment is about the question being answered
            assert f"Q-{['one', 'two', 'three'][i]}?" in json.dumps(client.calls[0]["messages"])
            assert done["result"]["answered"] == i + 1

        assert done["result"]["finished"] is True and done["result"]["question"] is None

        with pytest.raises(ConflictError):  # nothing left to answer
            await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(
                    action_type=ActionType.PRACTICE, prompt="one more",
                    conversation_id=conversation_id,
                ),
            )
        # The chat never touches official progress.
        attempts_after = (await session.execute(select(func.count()).select_from(Attempt))).scalar_one()
        assert attempts_after == attempts_before

    async def test_other_users_cannot_continue_the_conversation(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        intruder = await _employee(session, organization, "Intruder")
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.PRACTICE, prompt=None, lesson_id=lesson.id),
        )
        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None,
            replies=[json.dumps({"questions": ["a?", "b?", "c?"]})],
        )
        conversation_id = uuid.UUID(_done(events)["conversation_id"])
        with pytest.raises(NotFoundError):
            await prepare_scenario(
                session, user=intruder,
                **_prep_kwargs(
                    action_type=ActionType.PRACTICE, prompt="x", conversation_id=conversation_id,
                ),
            )


class TestRecommend:
    async def test_only_own_unfinished_assignments_ranked_by_deadline(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        other = await _employee(session, organization, "Other")
        now = datetime.now(timezone.utc)
        spec = [
            ("Overdue", dict(due_at=now - timedelta(days=2))),
            ("Soon", dict(due_at=now + timedelta(days=1))),
            ("Later", dict(due_at=now + timedelta(days=30))),
            ("Whenever", dict(due_at=None, required=False)),
            ("Finished", dict(due_at=now - timedelta(days=5), status="completed")),
            ("Revoked", dict(due_at=now - timedelta(days=6), status="revoked")),
            ("Fifth", dict(due_at=now + timedelta(days=60))),
        ]
        for title, kw in spec:
            lesson, version = await _lesson(session, organization, admin, title=title)
            await _assign(session, organization, admin, emp, lesson, version, **kw)
        foreign, fv = await _lesson(session, organization, admin, title="NotMine")
        await _assign(session, organization, admin, other, foreign, fv, due_at=now - timedelta(days=9))

        ctx = await prepare_scenario(
            session, user=emp, **_prep_kwargs(action_type=ActionType.RECOMMEND, prompt=None)
        )
        events, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=["Start with Overdue."]
        )
        done = _done(events)
        recs = done["result"]["recommendations"]
        assert [r["title"] for r in recs] == ["Overdue", "Soon", "Later"]
        assert recs[0]["overdue"] is True and recs[1]["overdue"] is False
        assert done["result"]["unfinished_total"] == 5
        sent = json.dumps(client.calls[0]["messages"])
        assert "NotMine" not in sent and "Finished" not in sent and "Revoked" not in sent

    async def test_nothing_to_recommend_needs_no_model_call(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version, status="completed")
        ctx = await prepare_scenario(
            session, user=emp, **_prep_kwargs(action_type=ActionType.RECOMMEND, prompt=None)
        )
        events, client = await _run(monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[])
        done = _done(events)
        assert done["result"]["recommendations"] == []
        assert client.calls == []


class TestLessonQa:
    """Q&A without a search index: the open lesson alone (see test_ai_rag.py for search)."""

    async def test_open_lesson_is_the_cited_source_and_no_answer_keys_are_sent(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin, title="Open one")
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="where are exits?", lesson_id=lesson.id),
        )
        events, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt="where are exits?",
            replies=["Exits have green signs [1]."],
        )
        done = _done(events)
        assert done["result"]["is_from_knowledge_base"] is True
        (source,) = done["result"]["sources"]
        assert source["lesson_id"] == str(lesson.id) and source["title"] == "Open one"
        assert source["url"] == f"/lessons/{lesson.id}" and source["lesson_version"] == version.version_number

        system = client.calls[0]["messages"][0]["content"]
        assert "Fire exits are marked" in system
        assert "correct_option_key" not in system and "correct" not in system.split("<sources>")[1]
        assert client.calls[0]["tools"] == []  # no tools: the model only reads the sources

    async def test_unprovided_citations_are_not_sources(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="exits?", lesson_id=lesson.id),
        )
        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt="exits?",
            replies=["See [7] and [2], also https://evil.example/fake [3]."],
        )
        result = _done(events)["result"]
        # a citation the server did not provide is not a source; the answer is not "from the base"
        assert result["is_from_knowledge_base"] is False and result["sources"] == []
        assert result["origin"] == "general_knowledge"

    async def test_follow_up_replays_history(self, monkeypatch, session, organization, admin):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="What is evacuation?", lesson_id=lesson.id),
        )
        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt="What is evacuation?",
            replies=["Leaving a building in an organized way [1]."],
        )
        conversation_id = uuid.UUID(_done(events)["conversation_id"])

        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(
                action_type=ActionType.LESSON_QA, prompt="Simpler please", lesson_id=lesson.id,
                conversation_id=conversation_id,
            ),
        )
        assert [(e.prompt, e.answer, e.lessons) for e in ctx.history] == [
            ("What is evacuation?", "Leaving a building in an organized way [1].", [str(lesson.id)])
        ]
        _, client = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt="Simpler please", replies=["Getting out [1]."]
        )
        roles = [m["role"] for m in client.calls[0]["messages"]]
        assert roles == ["system", "user", "assistant", "user"]

    async def test_conversation_of_another_scenario_is_not_found(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="hello"),
        )
        events, _ = await _run(monkeypatch, session, user=emp, ctx=ctx, prompt="hello", replies=["hi"])
        conversation_id = uuid.UUID(_done(events)["conversation_id"])
        with pytest.raises(NotFoundError):
            await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(
                    action_type=ActionType.PRACTICE, prompt="x", conversation_id=conversation_id
                ),
            )


# --------------------------------------------------------------------------
# Admin analytics
# --------------------------------------------------------------------------


class TestAnalytics:
    async def test_summary_has_laggards_and_lesson_averages_without_emails(
        self, monkeypatch, session, organization, admin
    ):
        late = await _employee(session, organization, "Lena")
        fine = await _employee(session, organization, "Fred")
        lesson, version = await _lesson(session, organization, admin, title="Safety basics")
        now = datetime.now(timezone.utc)
        await _assign(session, organization, admin, late, lesson, version, due_at=now - timedelta(days=12))
        done_a = await _assign(
            session, organization, admin, fine, lesson, version,
            due_at=now - timedelta(days=1), status="completed",
        )
        session.add(Attempt(
            assignment_id=done_a.id, employee_id=fine.id, lesson_version_id=version.id,
            status="completed", progress_percent=100, score_percent=80,
        ))
        await session.flush()

        ctx = await prepare_scenario(
            session, user=admin,
            **_prep_kwargs(action_type=ActionType.ANALYTICS_QA, prompt="who is behind?"),
        )
        events, client = await _run(
            monkeypatch, session, user=admin, ctx=ctx, prompt="who is behind?",
            replies=["Lena Worker is behind."],
        )
        done = _done(events)
        system = client.calls[0]["messages"][0]["content"]
        assert "Lena Worker" in system and "12 days late" in system
        assert "Fred Worker" not in system  # finished on time is not "behind"
        assert '"Safety basics": assigned 2, completed 1 (50.0%), average correct answers 80.0%' in system
        assert "@test.local" not in system
        assert client.calls[0]["tools"] == []
        data = done["result"]["summary"]
        assert data["employees_behind_total"] == 1
        assert data["overdue_assignments"] == 1

    async def test_analytics_is_tenant_scoped(
        self, monkeypatch, session, organization, other_organization, admin
    ):
        stranger = User(
            organization_id=other_organization.id, email="s@test.local", first_name="Stranger",
            last_name="Elsewhere", status="active", role_code="employee",
        )
        other_admin = User(
            organization_id=other_organization.id, email="oa2@test.local", first_name="OA",
            last_name="X", status="active", role_code="admin",
        )
        session.add_all([stranger, other_admin])
        await session.flush()
        lesson, version = await _lesson(session, other_organization, other_admin, title="Foreign")
        await _assign(
            session, other_organization, other_admin, stranger, lesson, version,
            due_at=datetime.now(timezone.utc) - timedelta(days=3),
        )
        ctx = await prepare_scenario(
            session, user=admin, **_prep_kwargs(action_type=ActionType.ANALYTICS_QA, prompt="q")
        )
        _, client = await _run(monkeypatch, session, user=admin, ctx=ctx, prompt="q", replies=["ok"])
        system = client.calls[0]["messages"][0]["content"]
        assert "Stranger" not in system and "Foreign" not in system


# --------------------------------------------------------------------------
# Editor: proposals, confirmation, no silent changes
# --------------------------------------------------------------------------


async def _text_block(session, version):
    return (
        await session.execute(
            select(Block).where(Block.lesson_version_id == version.id, Block.type == "text")
        )
    ).scalar_one()


class TestEditor:
    async def _improve(self, monkeypatch, session, admin, lesson, block, action, replies):
        ctx = await prepare_scenario(
            session, user=admin,
            **_prep_kwargs(action_type=action, prompt="make it clearer", lesson_id=lesson.id, block_id=block.id),
        )
        return await _run(monkeypatch, session, user=admin, ctx=ctx, prompt="make it clearer", replies=replies)

    async def test_improve_creates_proposal_and_leaves_lesson_untouched(
        self, monkeypatch, session, organization, admin
    ):
        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        original = dict(block.payload)
        versions_before = (await session.execute(
            select(func.count()).select_from(LessonVersion).where(LessonVersion.lesson_id == lesson.id)
        )).scalar_one()

        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>Green signs <strong>always</strong> mark exits.</p>"})],
        )
        proposal = _events(events, "proposal")[0]
        assert proposal["status"] == "pending" and proposal["operation"] == "replace_block"
        assert proposal["before"] == original
        assert "Green signs" in proposal["payload"]["content"]
        assert _done(events)["result"]["proposal"]["proposal_id"] == proposal["proposal_id"]

        await session.refresh(block)
        assert block.payload == original  # nothing changed without confirmation
        versions_after = (await session.execute(
            select(func.count()).select_from(LessonVersion).where(LessonVersion.lesson_id == lesson.id)
        )).scalar_one()
        assert versions_after == versions_before

    async def test_apply_writes_to_a_new_draft_and_only_once(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.editor import apply_proposal

        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>Rewritten text.</p>"})],
        )
        pid = uuid.UUID(_events(events, "proposal")[0]["proposal_id"])

        applied = await apply_proposal(
            session, organization_id=organization.id, actor_id=admin.id, proposal_id=pid
        )
        assert applied["proposal"]["status"] == "applied"
        assert applied["block"]["type"] == "text"

        await session.refresh(block)
        assert "Fire exits" in block.payload["content"]  # the published version is immutable
        draft_block = await session.get(Block, uuid.UUID(applied["block"]["id"]))
        assert draft_block.payload == {"content": "<p>Rewritten text.</p>"}
        assert draft_block.lesson_version_id != version.id

        with pytest.raises(ConflictError):
            await apply_proposal(
                session, organization_id=organization.id, actor_id=admin.id, proposal_id=pid
            )

    async def test_reject_keeps_lesson_and_blocks_apply(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.editor import apply_proposal, reject_proposal

        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>New.</p>"})],
        )
        pid = uuid.UUID(_events(events, "proposal")[0]["proposal_id"])
        rejected = await reject_proposal(
            session, organization_id=organization.id, actor_id=admin.id, proposal_id=pid
        )
        assert rejected["status"] == "rejected"
        with pytest.raises(ConflictError):
            await apply_proposal(
                session, organization_id=organization.id, actor_id=admin.id, proposal_id=pid
            )
        drafts = (await session.execute(
            select(func.count()).select_from(LessonVersion).where(
                LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft"
            )
        )).scalar_one()
        assert drafts == 0

    async def test_apply_refuses_when_block_changed_since_suggestion(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.editor import apply_proposal
        from app.lessons.service import update_block

        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>Suggested.</p>"})],
        )
        pid = uuid.UUID(_events(events, "proposal")[0]["proposal_id"])
        await update_block(  # the author edits the block by hand meanwhile
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            block_id=block.id, payload={"content": "<p>Hand edit.</p>"},
        )
        with pytest.raises(ConflictError):
            await apply_proposal(
                session, organization_id=organization.id, actor_id=admin.id, proposal_id=pid
            )

    async def test_other_tenant_cannot_apply(
        self, monkeypatch, session, organization, other_organization, admin
    ):
        from app.ai.editor import apply_proposal

        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>x</p>"})],
        )
        pid = uuid.UUID(_events(events, "proposal")[0]["proposal_id"])
        with pytest.raises(NotFoundError):
            await apply_proposal(
                session, organization_id=other_organization.id, actor_id=admin.id, proposal_id=pid
            )

    async def test_shorten_must_be_shorter(self, monkeypatch, session, organization, admin):
        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        longer = json.dumps({"content": "<p>" + "Much longer rewritten text. " * 10 + "</p>"})
        shorter = json.dumps({"content": "<p>Exits: green.</p>"})

        events, client = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.SHORTEN_TEXT, [longer, shorter]
        )
        assert _events(events, "proposal")[0]["payload"]["content"] == "<p>Exits: green.</p>"
        assert len(client.calls) == 2

        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.SHORTEN_TEXT, [longer, longer]
        )
        assert _events(events, "error") and not _events(events, "proposal")

    async def test_generated_content_is_sanitized(self, monkeypatch, session, organization, admin):
        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        events, _ = await self._improve(
            monkeypatch, session, admin, lesson, block, ActionType.IMPROVE_TEXT,
            [json.dumps({"content": "<p>ok</p><script>alert(1)</script>"})],
        )
        assert "<script>" not in _events(events, "proposal")[0]["payload"]["content"]

    async def _generate(self, monkeypatch, session, admin, lesson, block_type, reply):
        ctx = await prepare_scenario(
            session, user=admin,
            **_prep_kwargs(
                action_type=ActionType.GENERATE_BLOCK, prompt="fire extinguishers",
                lesson_id=lesson.id, block_type=block_type,
            ),
        )
        return await _run(
            monkeypatch, session, user=admin, ctx=ctx, prompt="fire extinguishers", replies=[reply]
        )

    async def test_generate_question_with_four_options_and_apply(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.editor import apply_proposal

        lesson, version = await _lesson(session, organization, admin)
        reply = json.dumps({
            "prompt": "Which extinguisher fits electrical fires?",
            "options": ["CO2", "Water", "Foam", "Sand bucket"],
            "correct_index": 0,
        })
        events, _ = await self._generate(
            monkeypatch, session, admin, lesson, GeneratedBlockType.QUESTION_SINGLE, reply
        )
        proposal = _events(events, "proposal")[0]
        assert proposal["operation"] == "add_block" and proposal["block_type"] == "question_single"
        payload = proposal["payload"]
        assert len(payload["options"]) == 4
        assert payload["options"][payload["correct_option_key"]] == "CO2"

        blocks_before = (await session.execute(
            select(func.count()).select_from(Block).where(Block.lesson_version_id == version.id)
        )).scalar_one()
        applied = await apply_proposal(
            session, organization_id=organization.id, actor_id=admin.id,
            proposal_id=uuid.UUID(proposal["proposal_id"]),
        )
        assert applied["block"]["type"] == "question_single"
        new_block = await session.get(Block, uuid.UUID(applied["block"]["id"]))
        assert new_block.lesson_version_id != version.id
        assert new_block.position == blocks_before + 1

    async def test_generate_definition_card_and_text(self, monkeypatch, session, organization, admin):
        lesson, _version = await _lesson(session, organization, admin)
        events, _ = await self._generate(
            monkeypatch, session, admin, lesson, GeneratedBlockType.DEFINITION_CARD,
            json.dumps({"term": "CO2 extinguisher", "definition": "Uses carbon dioxide gas."}),
        )
        proposal = _events(events, "proposal")[0]
        assert proposal["block_type"] == "definition_card"
        assert proposal["payload"] == {"term": "CO2 extinguisher", "definition": "Uses carbon dioxide gas."}

        events, _ = await self._generate(
            monkeypatch, session, admin, lesson, GeneratedBlockType.TEXT,
            json.dumps({"content": "<p>Extinguishers must be checked yearly.</p>"}),
        )
        assert _events(events, "proposal")[0]["block_type"] == "text"

    async def test_bad_question_is_retried_then_fails(self, monkeypatch, session, organization, admin):
        lesson, _version = await _lesson(session, organization, admin)
        three = json.dumps({"prompt": "q?", "options": ["a", "b", "c"], "correct_index": 0})
        ctx = await prepare_scenario(
            session, user=admin,
            **_prep_kwargs(
                action_type=ActionType.GENERATE_BLOCK, prompt="t", lesson_id=lesson.id,
                block_type=GeneratedBlockType.QUESTION_SINGLE,
            ),
        )
        events, client = await _run(
            monkeypatch, session, user=admin, ctx=ctx, prompt="t", replies=[three, three]
        )
        assert _events(events, "error") and not _events(events, "proposal")
        assert len(client.calls) == 2


# --------------------------------------------------------------------------
# Visibility of sessions and the existing agent
# --------------------------------------------------------------------------


class TestSessionsAndAgent:
    async def test_learning_chats_are_private_to_their_author(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.service import get_ai_session_detail, list_ai_sessions

        emp = await _employee(session, organization)
        ctx = await prepare_scenario(
            session, user=emp, **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="private question")
        )
        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt="private question", replies=["answer"]
        )
        employee_session = uuid.UUID(_done(events)["session_id"])

        admin_ctx = ScenarioContext()
        await _run(monkeypatch, session, user=admin, ctx=admin_ctx, prompt="list departments", replies=["done"])

        def listing(user):
            return list_ai_sessions(
                session, organization_id=organization.id, viewer_id=user.id,
                viewer_is_admin=user.role_code == "admin", limit=50, offset=0,
            )

        admin_items, _ = await listing(admin)
        assert employee_session not in {s.id for s in admin_items}
        assert {s.action_type for s in admin_items} == {"agent"}
        emp_items, _ = await listing(emp)
        assert [s.id for s in emp_items] == [employee_session]

        assert await get_ai_session_detail(
            session, organization_id=organization.id, session_id=employee_session,
            viewer_id=admin.id, viewer_is_admin=True,
        ) is None

    async def test_agent_default_scenario_still_runs_with_admin_tools(
        self, monkeypatch, session, organization, admin
    ):
        replies = [
            {"tool_calls": [{"id": "1", "name": "list_courses", "arguments": {}}]},
            "No courses yet.",
        ]
        events, client = await _run(
            monkeypatch, session, user=admin, ctx=ScenarioContext(), prompt="courses?", replies=replies
        )
        done = _done(events)
        assert done["action_type"] == "agent" and done["actions_count"] == 1
        assert len(client.calls[0]["tools"]) == 24

    async def test_session_records_action_type_and_conversation(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.models import AiSession

        events, _ = await _run(
            monkeypatch, session, user=admin, ctx=ScenarioContext(), prompt="hello", replies=["hi"]
        )
        started = _events(events, "session_started")[0]
        row = await session.get(AiSession, uuid.UUID(started["session_id"]))
        assert row.action_type == "agent"
        assert str(row.conversation_id) == started["conversation_id"] == str(row.id)


# --------------------------------------------------------------------------
# Audit and outbox events
# --------------------------------------------------------------------------


async def _events_of(session, organization, event_type):
    from app.events.models import OutboxEvent

    result = await session.execute(
        select(OutboxEvent).where(
            OutboxEvent.organization_id == organization.id, OutboxEvent.event_type == event_type
        )
    )
    return list(result.scalars())


async def _audits_of(session, organization, action):
    from app.audit.models import AuditRecord

    result = await session.execute(
        select(AuditRecord).where(
            AuditRecord.organization_id == organization.id, AuditRecord.action == action
        )
    )
    return list(result.scalars())


class TestAuditAndEvents:
    async def test_session_completion_is_audited_and_evented(
        self, monkeypatch, session, organization, admin
    ):
        events, _ = await _run(
            monkeypatch, session, user=admin, ctx=ScenarioContext(), prompt="hello", replies=["hi"]
        )
        sid = uuid.UUID(_done(events)["session_id"])
        (event,) = await _events_of(session, organization, "ai.session.completed")
        assert event.aggregate_id == sid and event.payload["action_type"] == "agent"
        (audit,) = await _audits_of(session, organization, "ai.session.completed")
        assert audit.target_id == sid and audit.actor_user_id == admin.id
        assert audit.metadata_json["status"] == "completed"

    async def test_proposal_lifecycle_is_audited_and_evented_without_content(
        self, monkeypatch, session, organization, admin
    ):
        from app.ai.editor import apply_proposal, reject_proposal

        lesson, version = await _lesson(session, organization, admin)
        block = await _text_block(session, version)
        suggestions = []
        for text in ("<p>CONTENT-ONE</p>", "<p>CONTENT-TWO</p>"):
            ctx = await prepare_scenario(
                session, user=admin,
                **_prep_kwargs(
                    action_type=ActionType.IMPROVE_TEXT, prompt=None,
                    lesson_id=lesson.id, block_id=block.id,
                ),
            )
            events, _ = await _run(
                monkeypatch, session, user=admin, ctx=ctx, prompt=None,
                replies=[json.dumps({"content": text})],
            )
            suggestions.append(uuid.UUID(_events(events, "proposal")[0]["proposal_id"]))

        created = await _events_of(session, organization, "ai.proposal.created")
        assert {e.aggregate_id for e in created} == set(suggestions)
        assert len(await _audits_of(session, organization, "ai.proposal.created")) == 2

        await apply_proposal(
            session, organization_id=organization.id, actor_id=admin.id, proposal_id=suggestions[0]
        )
        await reject_proposal(
            session, organization_id=organization.id, actor_id=admin.id, proposal_id=suggestions[1]
        )
        (applied,) = await _events_of(session, organization, "ai.proposal.applied")
        (rejected,) = await _events_of(session, organization, "ai.proposal.rejected")
        assert applied.aggregate_id == suggestions[0] and applied.actor_id == admin.id
        assert rejected.aggregate_id == suggestions[1]
        (audit,) = await _audits_of(session, organization, "ai.proposal.applied")
        assert audit.target_id == suggestions[0] and audit.metadata_json["operation"] == "replace_block"
        assert len(await _audits_of(session, organization, "ai.proposal.rejected")) == 1

        # ids and kinds only: suggested text never reaches events or the audit log
        blob = json.dumps([e.payload for e in created + [applied, rejected]], default=str)
        blob += json.dumps([a.metadata_json for a in await _audits_of(session, organization, "ai.proposal.created")])
        assert "CONTENT" not in blob

    async def test_finishing_a_practice_is_evented_once(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        ctx = await prepare_scenario(
            session, user=emp,
            **_prep_kwargs(action_type=ActionType.PRACTICE, prompt=None, lesson_id=lesson.id),
        )
        events, _ = await _run(
            monkeypatch, session, user=emp, ctx=ctx, prompt=None,
            replies=[json.dumps({"questions": ["a?", "b?", "c?"]})],
        )
        conversation_id = uuid.UUID(_done(events)["conversation_id"])

        for i in range(3):
            assert await _events_of(session, organization, "ai.practice.completed") == []
            ctx = await prepare_scenario(
                session, user=emp,
                **_prep_kwargs(
                    action_type=ActionType.PRACTICE, prompt=f"PRIVATE-ANSWER-{i}",
                    conversation_id=conversation_id,
                ),
            )
            await _run(
                monkeypatch, session, user=emp, ctx=ctx, prompt=f"PRIVATE-ANSWER-{i}", replies=["ok"]
            )

        (event,) = await _events_of(session, organization, "ai.practice.completed")
        assert event.actor_id == emp.id and event.payload["questions"] == 3
        assert event.payload["lesson_id"] == str(lesson.id)
        (audit,) = await _audits_of(session, organization, "ai.practice.completed")
        assert audit.actor_user_id == emp.id
        assert "PRIVATE-ANSWER" not in json.dumps(event.payload) + json.dumps(audit.metadata_json)

    async def test_every_scenario_session_leaves_started_and_completed_trails(
        self, monkeypatch, session, organization, admin
    ):
        emp = await _employee(session, organization)
        ctx = await prepare_scenario(
            session, user=emp, **_prep_kwargs(action_type=ActionType.RECOMMEND, prompt=None)
        )
        await _run(monkeypatch, session, user=emp, ctx=ctx, prompt=None, replies=[])
        for action in ("ai.session.started", "ai.session.completed"):
            (audit,) = await _audits_of(session, organization, action)
            assert audit.metadata_json["action_type"] == "recommend"
            assert audit.actor_user_id == emp.id
