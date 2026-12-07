"""Label map of one dialog: `[KIND_N]` <-> value, people as one label with name-part labels.

Labels are numbered in order of appearance, so the same history always yields the same labels; every
known spelling of a value (e.g. "Иван Петров" and "Петров Иван") points to one label.
"""

import json
import re

import msgspec

from app.domains.ai.pii.matcher import Matcher, normalize
from app.domains.ai.pii.patterns import TOKEN_RE
from app.domains.ai.pii.types import NamePart, PiiKind

_PERSON = re.compile(rf"\[{PiiKind.person.value}_\d+\]")


class VaultState(msgspec.Struct):
    counters: dict[str, int] = {}
    values: dict[str, str] = {}
    aliases: dict[str, str] = {}


def _join(*parts: str | None) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


class PiiVault:
    def __init__(self, state: VaultState | None = None) -> None:
        self._state = state or VaultState()
        self.dirty = False
        self._matcher: Matcher | None = None

    @property
    def size(self) -> int:
        return len(self._state.values)

    def dumps(self) -> str:
        return msgspec.json.encode(self._state).decode()

    @classmethod
    def loads(cls, raw: str) -> PiiVault:
        return cls(msgspec.json.decode(raw, type=VaultState))

    def _new_token(self, kind: PiiKind) -> str:
        number = self._state.counters.get(kind.value, 0) + 1
        self._state.counters[kind.value] = number
        return f"[{kind.value}_{number}]"

    def _alias(self, surface: str, token: str) -> None:
        key = normalize(surface)
        if key and key not in self._state.aliases:
            self._state.aliases[key] = token
            self._matcher = None
            self.dirty = True

    def token(self, kind: PiiKind, surface: str) -> str:
        key = normalize(surface)
        known = self._state.aliases.get(key)
        if known is not None:
            return known
        token = self._new_token(kind)
        self._state.values[token] = surface.strip()
        self._alias(surface, token)
        return token

    def person(self, first: str | None, last: str | None, middle: str | None = None) -> str:
        """One label for one person; name parts get `[PERSON_N.first]`-style labels of the same N."""
        parts = [
            (p, v.strip())
            for p, v in ((NamePart.first, first), (NamePart.last, last), (NamePart.middle, middle))
            if v and v.strip()
        ]
        if len(parts) == 1:
            return self.token(PiiKind.person, parts[0][1])
        named = dict(parts)
        first, last, middle = named.get(NamePart.first), named.get(NamePart.last), named.get(NamePart.middle)
        display = _join(first, middle, last)
        variants = [display, _join(last, first, middle), _join(first, last), _join(last, first)]
        token = next(
            (t for v in variants if (t := self._state.aliases.get(normalize(v))) and _PERSON.fullmatch(t)),
            None,
        )
        if token is None:
            token = self._new_token(PiiKind.person)
            self._state.values[token] = display
            self.dirty = True
        for variant in variants:
            self._alias(variant, token)
        for part, value in parts:
            part_token = f"{token[:-1]}.{part.value}]"
            if part_token not in self._state.values:
                self._state.values[part_token] = value
                self.dirty = True
            self._alias(value, part_token)
        return token

    def matcher(self) -> Matcher:
        if self._matcher is None:
            self._matcher = Matcher(self._state.aliases)
        return self._matcher

    def value(self, token: str) -> str | None:
        return self._state.values.get(token)

    def unmask(self, text: str) -> str:
        return TOKEN_RE.sub(lambda m: self._state.values.get(m.group(), m.group()), text)

    def unmask_in_json(self, text: str) -> str:
        """Restore labels inside JSON source text: values are escaped as JSON string content."""

        def restore(match: re.Match[str]) -> str:
            value = self._state.values.get(match.group())
            return match.group() if value is None else json.dumps(value, ensure_ascii=False)[1:-1]

        return TOKEN_RE.sub(restore, text)
