"""Shared test data and probes for AI-01: personal data is replaced with labels before the provider."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text

from app.db.session import get_sessionmaker

Messages = list[dict[str, object]]


@dataclass(frozen=True)
class Person:
    first: str
    last: str
    email: str

    @property
    def full(self) -> str:
        return f"{self.first} {self.last}"


IVAN = Person("Иван", "Петров", "ivan.petrov@example.com")
MARIA = Person("Мария", "Сидорова", "maria.sidorova@example.com")
NEW_HIRE_EMAIL = "new.hire@example.com"
PHONE = "+7 (916) 123-45-67"
PHONE_DIGITS = "123-45-67"
SNILS = "112-233-445 95"
INN = "500100732259"
PASSPORT = "4510 123456"
CARD = "4111 1111 1111 1111"
KINDS = ("PERSON", "EMAIL", "PHONE", "SNILS", "INN", "PASSPORT", "CARD")


@dataclass(frozen=True)
class PiiMap:
    organization_id: str
    scope_type: str
    scope_id: str
    mapping_enc: bytes
    expires_at: datetime


def dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def labels(source: object, kind: str) -> list[str]:
    haystack = source if isinstance(source, str) else dump(source)
    return re.findall(rf"\[{kind}_\d+(?:\.(?:first|last|middle))?\]", haystack)


def first_label(source: object, kind: str) -> str | None:
    found = labels(source, kind)
    return found[0] if found else None


def numbered_label_present(source: object) -> bool:
    return any(labels(source, kind) for kind in KINDS)


def user_messages(messages: Messages) -> Messages:
    return [m for m in messages if m["role"] == "user"]


def tool_contents(messages: Messages) -> list[str]:
    return [str(m["content"]) for m in messages if m["role"] == "tool"]


def leaked(source: object, *values: str) -> list[str]:
    haystack = source if isinstance(source, str) else dump(source)
    return [v for v in values if v in haystack]


def plaintext_in(blob: bytes, *values: str) -> list[str]:
    found = []
    for value in values:
        escaped = json.dumps(value)[1:-1].encode()
        if value.encode() in blob or escaped in blob:
            found.append(value)
    return found


async def pii_maps() -> list[PiiMap]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT organization_id, scope_type, scope_id, mapping_enc, expires_at "
                    "FROM ai_pii_maps ORDER BY expires_at"
                )
            )
        ).all()
    result = []
    for row in rows:
        blob = row.mapping_enc
        raw = bytes(blob) if isinstance(blob, bytes | memoryview) else str(blob).encode()
        expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
        result.append(PiiMap(str(row.organization_id), str(row.scope_type), str(row.scope_id), raw, expires))
    return result


async def set_pii_map_expiry(expires_at: datetime, scope_id: str | None = None) -> None:
    statement = "UPDATE ai_pii_maps SET expires_at = :at"
    params: dict[str, object] = {"at": expires_at}
    if scope_id is not None:
        statement += " WHERE CAST(scope_id AS text) = :scope_id"
        params["scope_id"] = scope_id
    async with get_sessionmaker()() as session:
        await session.execute(text(statement), params)
        await session.commit()
