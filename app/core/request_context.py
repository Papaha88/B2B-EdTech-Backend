"""Per-request context (request id) shared with audit records and error bodies."""

import re
import uuid
from contextvars import ContextVar

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")


def normalize_request_id(raw: str | None) -> str:
    """Accept a sane incoming X-Request-ID, otherwise generate a new uuid4."""
    if raw and _VALID_REQUEST_ID.match(raw):
        return raw
    return str(uuid.uuid4())


def set_request_id(value: str) -> None:
    _request_id.set(value)


def current_request_id() -> str:
    value = _request_id.get()
    if value is None:
        value = str(uuid.uuid4())
        _request_id.set(value)
    return value


def peek_request_id() -> str | None:
    return _request_id.get()
