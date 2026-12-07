"""Provider clients refuse to send anything that did not pass through masking.

The masking wrapper (and the embeddings redaction) opens the guard for the duration of one provider call;
a raw client called outside it raises, so a forgotten call site fails in tests instead of leaking data.
Requests without user data (warm-up pings, connection checks) are opened explicitly with `pii_exempt`.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.config import get_settings
from app.domains.ai.pii.errors import PiiGuardError

_open: ContextVar[bool] = ContextVar("pii_guard_open", default=False)


def masking_enabled() -> bool:
    return get_settings().ai_pii_mode == "mask"


@contextmanager
def opened() -> Iterator[None]:
    token = _open.set(True)
    try:
        yield
    finally:
        _open.reset(token)


pii_exempt = opened


def require_masked() -> None:
    if masking_enabled() and not _open.get():
        raise PiiGuardError()
