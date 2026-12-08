import json
import unittest
from datetime import UTC, datetime

from app.db.base import AIPermissionMode
from app.domains.ai.actions import Prepared, match, read_description
from app.domains.ai.catalog import ModelSpec
from app.domains.ai.modes import Gate, gate, operation
from app.domains.ai.prompts import IDENTITY_POLICY, build_system_prompt
from app.domains.ai.runtime import _summary
from app.domains.ai.tools import ApiResult
from app.domains.assistant.scenarios import BASE_SYSTEM


class ActionPolicyTests(unittest.TestCase):
    def test_action_summaries_use_labels_without_internal_ids(self) -> None:
        for field, label in (
            ("title", "Охрана труда"),
            ("name", "Отдел продаж"),
            ("email", "user@example.com"),
        ):
            with self.subTest(field=field):
                body = {"id": "internal-id", field: label}
                self.assertEqual(_summary(ApiResult(201, body, "application/json")), label)
                self.assertEqual(body["id"], "internal-id")
        self.assertIsNone(_summary(ApiResult(201, {"id": "internal-id"}, "application/json")))

    def test_analytics_export_reaches_the_gate_in_every_mode(self) -> None:
        for path in ("/analytics/employees/export", "/api/v1/analytics/employees/export/"):
            with self.subTest(path=path):
                parsed = operation(
                    {
                        "name": "call_api",
                        "arguments": json.dumps({"method": "GET", "path": path}),
                    }
                )
                self.assertEqual(parsed, ("GET", "/api/v1/analytics/employees/export"))
                prepared = Prepared("GET", parsed[1], {}, None, None, {}, None, read_description(parsed[1]))
                self.assertEqual(prepared.description, "Выгрузка аналитики")
                for mode, expected in (
                    (AIPermissionMode.default, Gate.confirm),
                    (AIPermissionMode.accept_edits, Gate.allow),
                    (AIPermissionMode.auto, Gate.allow),
                    (AIPermissionMode.plan, Gate.block),
                ):
                    with self.subTest(mode=mode):
                        self.assertEqual(gate(mode, prepared), expected)
                self.assertFalse(prepared.mutating)

    def test_regular_reads_do_not_require_confirmation(self) -> None:
        for path in ("/departments", "/employees/u/roles", "/lessons", "/analytics/employees"):
            with self.subTest(path=path):
                self.assertIsNone(
                    operation(
                        {
                            "name": "call_api",
                            "arguments": json.dumps({"method": "GET", "path": path}),
                        }
                    )
                )

    def test_requested_mutations_require_confirmation_in_default_mode(self) -> None:
        for method, path in (
            ("POST", "/access/roles"),
            ("PATCH", "/access/roles/r"),
            ("DELETE", "/access/roles/r"),
            ("POST", "/employees/u/roles"),
            ("DELETE", "/employees/u/roles/observer"),
            ("POST", "/employees"),
            ("POST", "/workspaces/w/invite"),
            ("POST", "/departments"),
            ("PATCH", "/departments/d"),
            ("DELETE", "/departments/d"),
            ("POST", "/lessons"),
            ("PATCH", "/lessons/l"),
            ("DELETE", "/lessons/l"),
        ):
            with self.subTest(method=method, path=path):
                parsed = operation(
                    {
                        "name": "call_api",
                        "arguments": json.dumps({"method": method, "path": path}),
                    }
                )
                self.assertEqual(parsed, (method, "/api/v1" + path))
                matched = match(*parsed)
                spec, params = matched if matched else (None, {})
                prepared = Prepared(method, parsed[1], {}, {}, spec, params, None, "Change")
                self.assertEqual(gate(AIPermissionMode.default, prepared), Gate.confirm)
                self.assertEqual(gate(AIPermissionMode.auto, prepared), Gate.allow)
                self.assertEqual(gate(AIPermissionMode.plan, prepared), Gate.block)

    def test_public_identity_does_not_include_the_configured_model(self) -> None:
        prompt = build_system_prompt(
            user_name="User",
            user_email="user@example.com",
            role_code="admin",
            org_name="Company",
            model=ModelSpec(id="private-model-id", name="Private model display name"),
            now=datetime(2026, 12, 8, tzinfo=UTC),
            catalog="",
            attachments="",
            permission_mode=AIPermissionMode.default,
        )
        self.assertNotIn("private-model-id", prompt)
        self.assertNotIn("Private model display name", prompt)
        for system in (prompt, BASE_SYSTEM):
            self.assertIn(IDENTITY_POLICY, system)
            self.assertIn("Я — AI-ассистент платформы LearnFlow.", system)


if __name__ == "__main__":
    unittest.main()
