"""Keep one-time secrets out of access logs.

Google returns the user to the redirect page with `?code=...&state=...`. When the server also serves
the client (STATIC_DIR), that URL reaches uvicorn's access log. The code is useless without the PKCE
verifier and is single use, but it still has no place in a log file.
"""

import logging
import re

_SENSITIVE_QUERY = re.compile(
    r"(?<=[?&])(code|state|token|access_token|refresh_token|id_token)=[^&\s\"]*", re.I
)


def redact_query(path: str) -> str:
    return _SENSITIVE_QUERY.sub(lambda m: f"{m.group(1)}=[redacted]", path)


class AccessLogRedactor(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access: args = (client, method, full_path, http_version, status)
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            args = list(record.args)
            args[2] = redact_query(args[2])
            record.args = tuple(args)
        return True


def install() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogRedactor) for f in access.filters):
        access.addFilter(AccessLogRedactor())
