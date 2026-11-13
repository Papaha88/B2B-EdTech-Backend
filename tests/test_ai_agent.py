"""Tests for the AI agent: streaming SSE event flow with mocked LLM."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.ai.client import StreamResult


class MockAIClient:
    """Scripted LLM client that yields predetermined responses."""

    def __init__(self, *, api_key: str, base_url: str, model: str) -> None:
        self._model = model
        self._script: list[list[tuple[str, Any]]] = []

    def set_script(self, turns: list[list[tuple[str, Any]]]) -> None:
        """Each turn is a list of (delta_type, value) pairs to yield."""
        self._script = turns
        self._call_idx = 0

    @property
    def model(self) -> str:
        return self._model

    async def chat_stream_tokens(self, messages, tools, **kwargs):
        if self._call_idx >= len(self._script):
            # Final turn: just content, no tool calls
            yield "done", StreamResult(content="All done.", tool_calls=[], usage_tokens=100)
            return

        for delta_type, value in self._script[self._call_idx]:
            yield delta_type, value

        self._call_idx += 1


class TestAgentStreaming:
    @pytest.mark.asyncio
    async def test_agent_yields_correct_sse_sequence(self, session, organization, admin, monkeypatch):
        """Verify the SSE event sequence: session_started → thinking → tool_call → tool_result → done."""
        from app.ai import agent as agent_module

        # Mock settings to have an API key
        from app.infrastructure.config import Settings

        mock_settings = Settings(
            ai_api_key=__import__("pydantic").SecretStr("test-key"),
            ai_model="glm-5.3",
            ai_max_turns=10,
            ai_max_tokens=4096,
            ai_temperature=0.4,
            ai_request_timeout=30,
        )
        monkeypatch.setattr(agent_module, "get_settings", lambda: mock_settings)

        # Mock resolve_model to skip DB lookup
        async def mock_resolve_model(*, organization_id, requested=None):
            return "glm-5.3"
        monkeypatch.setattr(agent_module, "resolve_model", mock_resolve_model)

        # Mock session management (creates own sessions — can't see uncommitted test data)
        fake_session_id = str(uuid.uuid4())
        async def mock_create(*, organization_id, actor_id, prompt, model, attachments=None, **kw):
            return {"id": fake_session_id, "organization_id": str(organization_id), "status": "in_progress", "model": model}
        async def mock_complete(**kw):
            pass
        async def mock_log(**kw):
            pass
        monkeypatch.setattr(agent_module, "create_ai_session", mock_create)
        monkeypatch.setattr(agent_module, "complete_ai_session", mock_complete)
        monkeypatch.setattr(agent_module, "log_ai_action", mock_log)

        # Mock AIClient with scripted responses
        mock_client = MockAIClient(api_key="test", base_url="http://test", model="glm-5.3")
        mock_client.set_script([
            # Turn 1: thinking + tool call (list_departments)
            [
                ("content", "Let me check departments first. "),
                ("done", StreamResult(
                    content="Let me check departments first. ",
                    tool_calls=[{"id": "call_1", "name": "list_departments", "arguments": {}}],
                    usage_tokens=50,
                )),
            ],
            # Turn 2: final summary
            [
                ("content", "I found the departments. "),
                ("done", StreamResult(
                    content="I found the departments. Done!",
                    tool_calls=[],
                    usage_tokens=50,
                )),
            ],
        ])
        monkeypatch.setattr(agent_module, "AIClient", lambda **kw: mock_client)

        # Mock execute_tool to return canned result
        async def mock_execute_tool(tool_name, arguments, *, organization_id, actor_id):
            return {"success": True, "departments": [{"id": "abc", "name": "Engineering", "employees": 5}]}
        monkeypatch.setattr(agent_module, "execute_tool", mock_execute_tool)

        # Run the agent and collect events
        events = []
        async for event in agent_module.run_agent_streaming(
            organization_id=organization.id,
            actor_id=admin.id,
            prompt="List departments",
        ):
            events.append(event)

        # Verify event sequence
        event_types = [e["event"] for e in events]
        assert "session_started" in event_types
        assert "thinking" in event_types
        assert "tool_call" in event_types
        assert "tool_result" in event_types
        assert "done" in event_types

        # Verify session_started
        ss = json.loads(next(e for e in events if e["event"] == "session_started")["data"])
        assert ss["model"] == "glm-5.3"
        assert "session_id" in ss

        # Verify thinking content
        thinking_data = [json.loads(e["data"]) for e in events if e["event"] == "thinking"]
        assert any("departments" in t["text"] for t in thinking_data)

        # Verify tool_call
        tc = json.loads(next(e for e in events if e["event"] == "tool_call")["data"])
        assert tc["tool"] == "list_departments"

        # Verify tool_result
        tr = json.loads(next(e for e in events if e["event"] == "tool_result")["data"])
        assert tr["result"]["success"] is True
        assert "departments" in tr["result"]

        # Verify done
        done = json.loads(next(e for e in events if e["event"] == "done")["data"])
        assert "summary" in done
        assert done["actions_count"] == 1

    @pytest.mark.asyncio
    async def test_agent_emits_error_when_no_api_key(self, session, organization, admin, monkeypatch):
        """When AI_API_KEY is empty, the agent yields an error event."""
        from app.ai import agent as agent_module
        from app.infrastructure.config import Settings

        monkeypatch.setattr(agent_module, "get_settings", lambda: Settings(
            ai_api_key=__import__("pydantic").SecretStr(""),
        ))

        events = []
        async for event in agent_module.run_agent_streaming(
            organization_id=organization.id,
            actor_id=admin.id,
            prompt="test",
        ):
            events.append(event)

        assert len(events) == 1
        assert events[0]["event"] == "error"
        data = json.loads(events[0]["data"])
        assert "not configured" in data["message"].lower()

    @pytest.mark.asyncio
    async def test_agent_yields_error_on_max_turns(self, session, organization, admin, monkeypatch):
        """When max turns is exceeded, the agent yields an error."""
        from app.ai import agent as agent_module
        from app.ai.client import StreamResult
        from app.infrastructure.config import Settings

        monkeypatch.setattr(agent_module, "get_settings", lambda: Settings(
            ai_api_key=__import__("pydantic").SecretStr("test-key"),
            ai_max_turns=1,
            ai_request_timeout=10,
        ))

        async def mock_resolve_model(*, organization_id, requested=None):
            return "glm-5.3"
        monkeypatch.setattr(agent_module, "resolve_model", mock_resolve_model)

        # Mock session management
        async def mock_create(*, organization_id, actor_id, prompt, model, attachments=None, **kw):
            return {"id": str(uuid.uuid4()), "model": model}
        async def mock_complete(**kw):
            pass
        async def mock_log(**kw):
            pass
        monkeypatch.setattr(agent_module, "create_ai_session", mock_create)
        monkeypatch.setattr(agent_module, "complete_ai_session", mock_complete)
        monkeypatch.setattr(agent_module, "log_ai_action", mock_log)

        # Always return a tool call so max turns is hit
        mock_client = MockAIClient(api_key="t", base_url="x", model="m")
        mock_client.set_script([
            [("done", StreamResult(content="", tool_calls=[
                {"id": "c1", "name": "list_departments", "arguments": {}}
            ], usage_tokens=10))],
        ])
        # Keep returning tool calls forever
        original_call = mock_client.chat_stream_tokens
        async def endless_tool_calls(*a, **kw):
            yield "done", StreamResult(content="", tool_calls=[
                {"id": "c1", "name": "list_departments", "arguments": {}}
            ], usage_tokens=10)
        mock_client.chat_stream_tokens = endless_tool_calls

        monkeypatch.setattr(agent_module, "AIClient", lambda **kw: mock_client)

        async def mock_execute_tool(*a, **kw):
            return {"success": True}
        monkeypatch.setattr(agent_module, "execute_tool", mock_execute_tool)

        events = []
        async for event in agent_module.run_agent_streaming(
            organization_id=organization.id,
            actor_id=admin.id,
            prompt="loop",
        ):
            events.append(event)

        event_types = [e["event"] for e in events]
        assert "error" in event_types
        err = json.loads(next(e for e in events if e["event"] == "error")["data"])
        assert "max turns" in err["message"].lower()


class TestToolDefinitions:
    def test_all_tools_have_valid_schema(self):
        """Every tool definition has name, description and parameters."""
        from app.ai.tools import TOOL_DEFINITIONS

        assert len(TOOL_DEFINITIONS) == 24
        for td in TOOL_DEFINITIONS:
            assert td["type"] == "function"
            fn = td["function"]
            assert "name" in fn
            assert "description" in fn
            assert "parameters" in fn
            assert fn["parameters"]["type"] == "object"
            assert "properties" in fn["parameters"]

    def test_tool_handlers_cover_all_definitions(self):
        """Every defined tool has a registered handler."""
        from app.ai.tools import TOOL_DEFINITIONS, _TOOL_HANDLERS

        for td in TOOL_DEFINITIONS:
            assert td["function"]["name"] in _TOOL_HANDLERS, f"Missing handler for {td['function']['name']}"

    def test_image_block_not_in_tools(self):
        """Image blocks are not available to the AI (cannot generate binary)."""
        from app.ai.tools import TOOL_DEFINITIONS

        tool_names = [td["function"]["name"] for td in TOOL_DEFINITIONS]
        assert "add_image_block" not in tool_names


class TestModelSelection:
    def test_default_model_and_available_list(self):
        from app.infrastructure.config import Settings

        s = Settings(_env_file=None)
        assert s.ai_model == "gpt-6-luna"
        assert s.ai_model in s.ai_available_models

    def test_available_models_parsed_from_csv_and_include_default(self):
        from app.infrastructure.config import Settings

        s = Settings(_env_file=None, ai_available_models="glm-5.3, other-model")
        assert s.ai_available_models == ["gpt-6-luna", "glm-5.3", "other-model"]

    @pytest.mark.asyncio
    async def test_resolve_model_prefers_requested(self):
        from app.ai.service import resolve_model

        assert await resolve_model(organization_id=uuid.uuid4(), requested="glm-5.3") == "glm-5.3"
