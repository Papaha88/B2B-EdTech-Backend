"""Permission modes of the agent: which tool calls run freely, which wait for the user, which are blocked."""

import copy
import enum
import json
from typing import Any

from app.db.base import AIPermissionMode
from app.domains.ai.actions import Prepared
from app.domains.ai.tools import TOOL_SPECS, ToolInputError, is_destructive, normalize_path

MUTATING_TOOLS = frozenset({"call_api", "upload_attachment"})
EXIT_PLAN_TOOL_NAME = "exit_plan_mode"
EXECUTION_MODES = frozenset({AIPermissionMode.default, AIPermissionMode.accept_edits, AIPermissionMode.auto})

EXIT_PLAN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": EXIT_PLAN_TOOL_NAME,
        "description": (
            "Present the finished plan to the user for approval and wait. Call it once the investigation "
            "is done. On approval the user picks how to execute it and you continue with the plan."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 20_000,
                    "description": "The plan in Markdown, in the user's language: concrete steps and API changes.",
                }
            },
            "required": ["plan"],
        },
    },
}

CALL_API_RULES = {
    AIPermissionMode.default: "Every modifying operation (POST/PUT/PATCH/DELETE) pauses for the user's confirmation.",
    AIPermissionMode.accept_edits: (
        "Creating and editing run immediately; DELETE, .../revoke, .../archive and irreversible "
        "operations pause for the user's confirmation."
    ),
    AIPermissionMode.plan: "Plan mode: only GET requests are allowed.",
    AIPermissionMode.auto: "All operations run immediately without confirmation.",
}


class Gate(enum.StrEnum):
    allow = "allow"
    confirm = "confirm"
    block = "block"


def operation(call: dict[str, Any]) -> tuple[str, str] | None:
    """Method and path of a call that may change data; None for reads and malformed calls."""
    if call["name"] not in MUTATING_TOOLS:
        return None
    try:
        args = json.loads(call["arguments"] or "{}")
        if not isinstance(args, dict):
            return None
        method = "POST" if call["name"] == "upload_attachment" else str(args.get("method", "")).upper()
        if method == "GET":
            return None
        return method, normalize_path(str(args.get("path", "")))
    except ValueError, ToolInputError:
        return None


def gate(mode: AIPermissionMode, prepared: Prepared) -> Gate:
    if not prepared.mutating or (prepared.spec is not None and prepared.spec.safe):
        return Gate.allow
    match mode:
        case AIPermissionMode.plan:
            return Gate.block
        case AIPermissionMode.auto:
            return Gate.allow
        case AIPermissionMode.accept_edits:
            risky = is_destructive(prepared.method, prepared.path) or not prepared.reversible_hint
            return Gate.confirm if risky else Gate.allow
        case _:
            return Gate.confirm


def tool_specs(mode: AIPermissionMode, *, project_tasks: bool = False) -> list[dict[str, Any]]:
    specs = copy.deepcopy(TOOL_SPECS)
    if not project_tasks:
        specs = [s for s in specs if s["function"]["name"] != "propose_project_tasks"]
    for spec in specs:
        function = spec["function"]
        if function["name"] == "call_api":
            function["description"] = f"{function['description']} {CALL_API_RULES[mode]}"
            if mode == AIPermissionMode.plan:
                function["parameters"]["properties"]["method"]["enum"] = ["GET"]
    if mode != AIPermissionMode.plan:
        return specs
    return [
        s for s in specs if s["function"]["name"] not in ("upload_attachment", "propose_memory_update")
    ] + [copy.deepcopy(EXIT_PLAN_TOOL)]
