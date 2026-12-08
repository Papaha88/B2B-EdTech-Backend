"""Knowledge bases an agent tool call works with: their rules follow the agent into the conversation.

A call references a space directly, through one of its pages, or through the project or department it belongs
to, by id in the request path or in the top-level fields of the request body. Listings and searches carry no
such id in the path and therefore reference nothing.
"""

import json
import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app.domains.ai.tools import ToolInputError, normalize_path

logger = logging.getLogger("app.ai.rules")

_UUID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_UUID_VALUE = re.compile(_UUID)
_PATHS = {
    "space": re.compile(rf"^/api/v1/kb/spaces/{_UUID}(?:/|$)"),
    "document": re.compile(rf"^/api/v1/kb/documents/{_UUID}(?:/|$)"),
    "project": re.compile(rf"^/api/v1/projects/{_UUID}(?:/|$)"),
    "department": re.compile(rf"^/api/v1/departments/{_UUID}(?:/|$)"),
}
_BODY_FIELDS = {
    "space": "space_id",
    "document": "document_id",
    "project": "project_id",
    "department": "department_id",
}
CHANGING_TOOLS = frozenset({"upload_attachment", "propose_memory_update"})


@dataclass(slots=True)
class References:
    spaces: list[uuid.UUID] = field(default_factory=list)
    documents: list[uuid.UUID] = field(default_factory=list)
    projects: list[uuid.UUID] = field(default_factory=list)
    departments: list[uuid.UUID] = field(default_factory=list)

    def _bucket(self, kind: str) -> list[uuid.UUID]:
        match kind:
            case "space":
                return self.spaces
            case "document":
                return self.documents
            case "project":
                return self.projects
            case "department":
                return self.departments
        raise ValueError(f"unknown reference kind {kind!r}")

    def add(self, kind: str, value: object) -> None:
        if isinstance(value, uuid.UUID):
            parsed = value
        elif isinstance(value, str) and _UUID_VALUE.fullmatch(value):
            parsed = uuid.UUID(value)
        else:
            return
        bucket = self._bucket(kind)
        if parsed not in bucket:
            bucket.append(parsed)

    def extend(self, other: References) -> None:
        for kind in _PATHS:
            for value in other._bucket(kind):
                self.add(kind, value)

    def __bool__(self) -> bool:
        return bool(self.spaces or self.documents or self.projects or self.departments)


def _arguments(call: Mapping[str, object]) -> dict[str, object]:
    try:
        parsed = json.loads(str(call.get("arguments") or "{}"))
    except ValueError:
        logger.debug("Tool call %s has malformed arguments", call.get("id"))
        return {}
    return parsed if isinstance(parsed, dict) else {}


def is_changing(call: Mapping[str, object]) -> bool:
    if call.get("name") in CHANGING_TOOLS:
        return True
    return call.get("name") == "call_api" and str(_arguments(call).get("method", "")).upper() != "GET"


def of_call(call: Mapping[str, object]) -> References:
    found = References()
    args = _arguments(call)
    name = call.get("name")
    if name == "propose_memory_update":
        found.add("space", args.get("space_id"))
        return found
    if name not in ("call_api", "upload_attachment"):
        return found
    try:
        path = normalize_path(str(args.get("path", "")))
    except ToolInputError as exc:
        logger.debug("Tool call %s references no knowledge base: %s", call.get("id"), exc)
        return found
    for kind, pattern in _PATHS.items():
        match = pattern.match(path)
        if match:
            found.add(kind, match.group(1))
    body = args.get("body")
    if isinstance(body, dict):
        for kind, key in _BODY_FIELDS.items():
            if key in body:
                found.add(kind, body[key])
    return found


def of_calls(calls: Iterable[Mapping[str, object]]) -> References:
    found = References()
    for call in calls:
        found.extend(of_call(call))
    return found
