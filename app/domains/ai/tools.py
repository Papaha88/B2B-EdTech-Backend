"""Agent tools. Every action goes through the real HTTP API in-process, authenticated as the user
who asked — so the agent has exactly the user's rights, validation, audit trail and domain events."""

import json
import re
import uuid
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import httpx
from litestar import Litestar

from app.core.security import create_token_pair
from app.domains.ai.web import READ_URL_TOOL, SEARCH_TOOL

API_PREFIX = "/api/v1"
BLOCKED_PREFIXES = (
    f"{API_PREFIX}/ai",
    f"{API_PREFIX}/auth",
    f"{API_PREFIX}/schema",
    f"{API_PREFIX}/settings",  # provider keys must never pass through tool arguments and logs
    f"{API_PREFIX}/kb/personal/export",  # reading someone's personal space is a human, audited decision
)
HIDDEN_FROM_CATALOG = BLOCKED_PREFIXES + (f"{API_PREFIX}/health", f"{API_PREFIX}/version")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
AGENT_HEADER = "X-AI-Agent"
DESTRUCTIVE_SUFFIXES = ("/revoke", "/archive")


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: uuid.UUID
    organization_id: uuid.UUID
    role_code: str
    email: str


@dataclass(slots=True)
class ApiResult:
    status: int
    body: Any
    content_type: str

    @property
    def ok(self) -> bool:
        return self.status < 400


class ToolInputError(Exception):
    pass


def normalize_path(path: str) -> str:
    path = (path or "").strip()
    if not path:
        raise ToolInputError("path is required")
    if "://" in path or ".." in path or "\\" in path or "?" in path or "#" in path:
        raise ToolInputError(
            "path must be an API path like /api/v1/courses (put query parameters into `query`)"
        )
    if not path.startswith("/"):
        path = "/" + path
    if not path.startswith(API_PREFIX + "/"):
        path = API_PREFIX + path
    if path.startswith(BLOCKED_PREFIXES):
        raise ToolInputError("This part of the API is not available to the agent")
    return path.rstrip("/") or path


def is_destructive(method: str, path: str) -> bool:
    method = method.upper()
    return method == "DELETE" or (method == "POST" and path.rstrip("/").endswith(DESTRUCTIVE_SUFFIXES))


def is_analytics_export(method: str, path: str) -> bool:
    return (
        method.upper() == "GET"
        and path.startswith(f"{API_PREFIX}/analytics/")
        and path.rstrip("/").endswith("/export")
    )


class ApiGateway:
    """Calls the Litestar app in-process (ASGI) with a freshly minted token of the acting user."""

    def __init__(self, app: Litestar) -> None:
        self.app = app
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="https://agent.internal",
            timeout=120,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        principal: Principal,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        request_id: str,
    ) -> ApiResult:
        token = create_token_pair(
            user_id=principal.user_id,
            organization_id=principal.organization_id,
            role_code=principal.role_code,
            email=principal.email,
        )["access_token"]
        params = {k: _query_value(v) for k, v in (query or {}).items() if v is not None}
        response = await self._client.request(
            method.upper(),
            path,
            params=params,
            json=body
            if files is None and method.upper() not in ("GET", "DELETE") and body is not None
            else None,
            files=files,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": request_id,
                AGENT_HEADER: "1",
            },
        )
        content_type = response.headers.get("content-type", "")
        if response.status_code == 204 or not response.content:
            parsed: Any = None
        elif "json" in content_type:
            parsed = response.json()
        elif content_type.startswith("text/"):
            parsed = response.text
        else:
            parsed = f"<binary {len(response.content)} bytes, {content_type}>"
        return ApiResult(response.status_code, parsed, content_type)

    # ------------------------------------------------------------- API catalog from OpenAPI

    @cached_property
    def openapi(self) -> dict[str, Any]:
        return self.app.openapi_schema.to_schema()

    @cached_property
    def operations(self) -> list[dict[str, Any]]:
        ops: list[dict[str, Any]] = []
        for path, item in self.openapi.get("paths", {}).items():
            if path.startswith(HIDDEN_FROM_CATALOG) or not path.startswith(API_PREFIX):
                continue
            for method, op in item.items():
                if method.upper() not in METHODS:
                    continue
                pattern = re.compile("^" + re.sub(r"\\{[^/]+?\\}", "[^/]+", re.escape(path)) + "$")
                ops.append({"method": method.upper(), "path": path, "op": op, "pattern": pattern})
        ops.sort(key=lambda o: (o["path"], METHODS.index(o["method"])))
        return ops

    def catalog_text(self) -> str:
        lines = []
        for o in self.operations:
            op = o["op"]
            query = [p["name"] for p in op.get("parameters", []) if p.get("in") == "query"]
            body = ""
            ref = (
                op.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema", {})
                .get("$ref")
            )
            if ref:
                body = f" body={ref.rsplit('/', 1)[-1]}"
            elif "multipart/form-data" in op.get("requestBody", {}).get("content", {}):
                body = " body=multipart"
            qs = f"?{','.join(query)}" if query else ""
            summary = op.get("summary") or op.get("operationId", "")
            lines.append(f"{o['method']} {o['path']}{qs}{body} — {summary}")
        return "\n".join(lines)

    def find_operation(self, method: str, path: str) -> dict[str, Any] | None:
        method = method.upper()
        exact = [o for o in self.operations if o["method"] == method and o["path"] == path]
        if exact:
            return exact[0]
        matches = [o for o in self.operations if o["method"] == method and o["pattern"].match(path)]
        # prefer the most specific template (fewest placeholders)
        matches.sort(key=lambda o: o["path"].count("{"))
        return matches[0] if matches else None

    def describe(self, method: str, path: str) -> dict[str, Any]:
        found = self.find_operation(method, path)
        if found is None:
            raise ToolInputError(f"No operation {method.upper()} {path}; check the API catalog")
        op = found["op"]
        components = self.openapi.get("components", {}).get("schemas", {})
        result: dict[str, Any] = {
            "method": found["method"],
            "path": found["path"],
            "summary": op.get("summary"),
            "parameters": [
                {
                    "name": p["name"],
                    "in": p.get("in"),
                    "required": p.get("required", False),
                    "schema": _resolve(p.get("schema", {}), components),
                }
                for p in op.get("parameters", [])
            ],
            "destructive": is_destructive(found["method"], found["path"]),
        }
        content = op.get("requestBody", {}).get("content", {})
        if "application/json" in content:
            result["request_body"] = _resolve(content["application/json"].get("schema", {}), components)
        elif "multipart/form-data" in content:
            result["request_body"] = "multipart/form-data with a `file` field: use the upload_attachment tool"
        responses = op.get("responses", {})
        for code in ("200", "201"):
            if code in responses:
                schema = responses[code].get("content", {}).get("application/json", {}).get("schema")
                if schema:
                    result["response"] = _resolve(schema, components, depth=3)
                break
        return result


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return [_query_value(v) for v in value]
    return value


def _resolve(schema: Any, components: dict[str, Any], depth: int = 6) -> Any:
    if depth <= 0:
        return {"type": "object"}
    if isinstance(schema, dict):
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            return _resolve(components.get(name, {}), components, depth - 1)
        return {
            k: _resolve(v, components, depth)
            for k, v in schema.items()
            if k not in {"title", "examples", "discriminator"}
        }
    if isinstance(schema, list):
        return [_resolve(v, components, depth) for v in schema]
    return schema


def truncate_json(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} characters; request a smaller page/filter]"


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "propose_project_tasks",
            "description": (
                "Prepare a structured project task plan from a sufficiently clear product idea or requirements. "
                "This never writes anything: it displays the complete proposal and waits for user approval. "
                "Use only while the request originates from a project task page. Include clear titles, actionable "
                "descriptions, testable acceptance criteria, task status, ISO-8601 deadlines only when specified, "
                "verified project member IDs as suggested assignees, and zero-based dependency indexes. "
                "Do not add guessed company facts or assign people unless there is evidence in current tasks/roles."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string"},
                    "tasks": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "minLength": 1, "maxLength": 255},
                                "description": {"type": ["string", "null"], "maxLength": 10000},
                                "acceptance_criteria": {
                                    "type": "array",
                                    "items": {"type": "string", "minLength": 1, "maxLength": 1000},
                                },
                                "status": {
                                    "type": "string",
                                    "enum": ["backlog", "ready", "in_progress", "in_review", "done"],
                                },
                                "due_at": {"type": ["string", "null"], "format": "date-time"},
                                "assignee_ids": {"type": "array", "items": {"type": "string"}},
                                "depends_on": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                            },
                            "required": [
                                "title",
                                "description",
                                "acceptance_criteria",
                                "status",
                                "due_at",
                                "assignee_ids",
                                "depends_on",
                            ],
                            "additionalProperties": False,
                        },
                    },
                    "warnings": {"type": "array", "items": {"type": "string", "maxLength": 500}},
                },
                "required": ["project_id", "tasks", "warnings"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "call_api",
            "description": (
                "Call one LMS REST API operation on behalf of the user (same permissions). "
                "Use the API catalog from the system prompt. Returns the HTTP status and JSON body."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": list(METHODS)},
                    "path": {
                        "type": "string",
                        "description": "Concrete path, e.g. /api/v1/lessons/3f6c…/blocks (no query string)",
                    },
                    "query": {
                        "type": "object",
                        "description": 'Query parameters, e.g. {"limit": 100, "offset": 0}',
                        "additionalProperties": True,
                    },
                    "body": {
                        "type": "object",
                        "description": "JSON request body for POST/PUT/PATCH",
                        "additionalProperties": True,
                    },
                    "intent": {
                        "type": "string",
                        "description": (
                            "One short sentence for the user, in their language, saying what this call "
                            "does, e.g. 'Создаю урок «Холодные звонки»'. Shown live in the UI."
                        ),
                    },
                },
                "required": ["method", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_api_operation",
            "description": "Get parameters and the JSON schema of the request/response body for an API operation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": list(METHODS)},
                    "path": {"type": "string", "description": "Path template or concrete path"},
                },
                "required": ["method", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_attachment",
            "description": "Read the extracted text of a document the user attached (paged by characters).",
            "parameters": {
                "type": "object",
                "properties": {
                    "attachment_id": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 20000},
                },
                "required": ["attachment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "upload_attachment",
            "description": (
                "Upload an attached file to a multipart API endpoint as its `file` field, e.g. "
                "POST /api/v1/lessons/{lesson_id}/images (image for an `image` block, returns asset id) or "
                "POST /api/v1/employees/imports (CSV of employees)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "attachment_id": {"type": "string"},
                    "path": {"type": "string", "description": "Concrete multipart endpoint path"},
                },
                "required": ["attachment_id", "path"],
            },
        },
    },
]

TOOL_SPECS.extend([SEARCH_TOOL, READ_URL_TOOL])
TOOL_SPECS.extend(
    [
        {
            "type": "function",
            "function": {
                "name": "load_skill",
                "description": (
                    "Load the full text of a skill listed in the system prompt (a procedure written for you by "
                    "people or learned earlier). Load it before following the skill."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"skill_id": {"type": "string", "description": "Skill id from the list"}},
                    "required": ["skill_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "propose_memory_update",
                "description": (
                    "Offer the user to remember something for future conversations: new content of the rules "
                    "or of a skill of a knowledge base. Nothing changes until the user (or a responsible "
                    "person) accepts it in the card shown in the chat. target_id: an existing rules or skill "
                    "page; omit it and give title+summary to propose a new skill; omit both to change the "
                    "space's rules. markdown is the COMPLETE new text of the page."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "space_id": {"type": "string"},
                        "target_id": {"type": ["string", "null"]},
                        "title": {"type": ["string", "null"], "maxLength": 255},
                        "summary": {"type": ["string", "null"], "maxLength": 1000},
                        "markdown": {"type": "string", "minLength": 1, "maxLength": 100000},
                        "reason": {"type": "string", "maxLength": 500},
                    },
                    "required": ["space_id", "markdown", "reason"],
                },
            },
        },
    ]
)
TOOL_SPECS.append(
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "Ask a clarification using a form and wait for the user. Always allows a custom text answer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "options": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "minLength": 1, "maxLength": 300},
                    },
                },
                "required": ["question"],
            },
        },
    }
)
