import json
import unittest
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.core.errors import ForbiddenError
from app.domains.assistant.scenarios import AIProviderError
from app.domains.transcription import meeting_notes as notes


class MeetingNotesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.event = SimpleNamespace(id=uuid.uuid4(), title="Planning", start_at=datetime.now(UTC))
        self.project = SimpleNamespace(id=uuid.uuid4(), name="Project", description="Description")
        self.space = SimpleNamespace(id=uuid.uuid4())
        self.ctx = SimpleNamespace(
            session=SimpleNamespace(info={}),
            user=object(),
            message=json.dumps({"event_id": str(self.event.id)}),
        )
        for target, value in (
            ("app.domains.transcription.meeting_controller.meeting_for", self.event),
            ("app.domains.transcription.meeting_notes.ready", SimpleNamespace(transcript="Decisions")),
            ("app.domains.transcription.meeting_notes.candidates", [(self.project, self.space)]),
        ):
            patcher = patch(target, new=AsyncMock(return_value=value))
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_recommendation_is_validated_against_allowed_projects(self):
        with patch.object(
            notes, "chat", AsyncMock(return_value=json.dumps({"project_id": str(self.project.id)}))
        ):
            reply = await notes.scenario(self.ctx)
            self.assertEqual(reply.suggestion, {"project_id": str(self.project.id)})
        with (
            patch.object(
                notes, "chat", AsyncMock(return_value=json.dumps({"project_id": str(uuid.uuid4())}))
            ),
            self.assertRaises(AIProviderError),
        ):
            await notes.scenario(self.ctx)

    async def test_forbidden_project_never_calls_model(self):
        self.ctx.message = json.dumps({"event_id": str(self.event.id), "project_id": str(uuid.uuid4())})
        with patch.object(notes, "chat", AsyncMock()) as chat:
            with self.assertRaises(ForbiddenError):
                await notes.scenario(self.ctx)
            chat.assert_not_awaited()

    async def test_summary_is_saved_in_selected_space_and_empty_output_is_rejected(self):
        self.ctx.message = json.dumps({"event_id": str(self.event.id), "project_id": str(self.project.id)})
        document = SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(notes, "chat", AsyncMock(return_value="## Decisions\n\nShip next week.")),
            patch.object(notes.access, "get_space", AsyncMock()),
            patch.object(notes.documents, "create", AsyncMock(return_value=document)) as create,
        ):
            reply = await notes.scenario(self.ctx)
            self.assertEqual(reply.suggestion["document_id"], str(document.id))
            self.assertIs(create.call_args.args[2], self.space)
            self.assertIn("Ship next week.", json.dumps(create.call_args.kwargs["doc"]))
        with patch.object(notes, "chat", AsyncMock(return_value="")), self.assertRaises(AIProviderError):
            await notes.scenario(self.ctx)
