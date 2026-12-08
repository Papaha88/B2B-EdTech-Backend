"""Shared value types of personal-data masking."""

import enum
import uuid
from dataclasses import dataclass

from app.db.base import AIPiiScopeType

type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
type Message = dict[str, JsonValue]


class PiiKind(enum.StrEnum):
    person = "PERSON"
    email = "EMAIL"
    phone = "PHONE"
    snils = "SNILS"
    inn = "INN"
    passport = "PASSPORT"
    card = "CARD"


class NamePart(enum.StrEnum):
    first = "first"
    last = "last"
    middle = "middle"


@dataclass(frozen=True, slots=True)
class Span:
    kind: PiiKind
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class PiiScope:
    """The dialog a label map belongs to: one person keeps one label across all its turns."""

    scope_type: AIPiiScopeType
    scope_id: uuid.UUID
    organization_id: uuid.UUID
    user_id: uuid.UUID
