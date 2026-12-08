"""Replace personal data with labels in a chat-completions payload, and labels with values in replies.

Detectors, in order of trust: values already labelled in this dialog, the organisation's own people,
format patterns (email, phone, SNILS, INN, passport, card), and NER for names in free text. Structured
data (JSON tool results, tool arguments) is masked by field name first: `first_name`, `email`, ...
UUIDs and existing labels are never touched.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from app.domains.ai.pii.directory import OrgDirectory
from app.domains.ai.pii.errors import PiiMaskingError
from app.domains.ai.pii.matcher import Matcher, fold, select_longest
from app.domains.ai.pii.ner import NerPool
from app.domains.ai.pii.patterns import UUID_RE, pattern_spans, protected_ranges
from app.domains.ai.pii.types import JsonValue, Message, NamePart, PiiKind, Span
from app.domains.ai.pii.vault import PiiVault

NAME_FIELDS = {"first_name": NamePart.first, "last_name": NamePart.last, "middle_name": NamePart.middle}
PERSON_FIELDS = frozenset({"full_name", "employee_name"})
CONTACT_FIELDS = {"email": PiiKind.email, "google_email": PiiKind.email, "phone": PiiKind.phone}
PII_FIELDS = frozenset({*NAME_FIELDS, *PERSON_FIELDS, *CONTACT_FIELDS})
MIN_TEXT_CHARS = 3
_LOOSE_FIELD = re.compile(rf'"({"|".join(sorted(PII_FIELDS))})"\s*:\s*"((?:[^"\\]|\\.){{1,320}})"')
_RANKS = {"known": 0, "directory": 1, "pattern": 2, "ner": 3}
# Outputs of these tools are public web pages and the platform's own API schemas: names in them are not the
# company's personal data, so the costly NER pass is skipped (employees, known values and formats still apply).
NO_NER_TOOLS = frozenset({"web_search", "read_url", "describe_api_operation"})

type TextHook = Callable[[str, bool], str]


@dataclass(slots=True)
class _Candidate:
    start: int
    end: int
    rank: int
    resolve: Callable[[], str]


def _tool_names(messages: list[Message]) -> dict[str, str]:
    """tool_call_id -> tool name, from the assistant messages that requested the calls."""
    names: dict[str, str] = {}
    for message in messages:
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(call, dict) and isinstance(function, dict):
                call_id, name = call.get("id"), function.get("name")
                if isinstance(call_id, str) and isinstance(name, str):
                    names[call_id] = name
    return names


def _is_pii_record(record: dict[str, JsonValue]) -> bool:
    return any(isinstance(record.get(key), str) and record.get(key) for key in PII_FIELDS)


def _str(record: dict[str, JsonValue], key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) and value.strip() else None


class PiiMasker:
    def __init__(self, vault: PiiVault, directory: OrgDirectory | None, ner: NerPool | None) -> None:
        self.vault = vault
        self._directory = directory
        self._ner = ner
        self._known: Matcher | None = None

    # ----------------------------------------------------------------- structured fields

    def _person(self, record: dict[str, JsonValue]) -> str | None:
        first, last, middle = (
            _str(record, "first_name"),
            _str(record, "last_name"),
            _str(record, "middle_name"),
        )
        if first or last or middle:
            return self.vault.person(first, last, middle)
        return None

    def _field(self, record: dict[str, JsonValue], key: str, value: str) -> str:
        if key in NAME_FIELDS:
            token = self._person(record)
            parts = sum(1 for name in NAME_FIELDS if _str(record, name))
            return token if token is None or parts == 1 else f"{token[:-1]}.{NAME_FIELDS[key].value}]"
        if key in CONTACT_FIELDS:
            return self.vault.token(CONTACT_FIELDS[key], value)
        return self.vault.token(PiiKind.person, value)

    def _register(self, record: dict[str, JsonValue]) -> None:
        if not _is_pii_record(record):
            return
        self._person(record)
        for key in (*PERSON_FIELDS, "name", *CONTACT_FIELDS):
            value = _str(record, key)
            if value is not None:
                self._field(record, key, value)

    def _register_loose(self, text: str) -> None:
        """Tool output cut off mid-JSON: still learn the values of PII fields from `"key": "value"` pairs."""
        for match in _LOOSE_FIELD.finditer(text):
            key, raw = match.group(1), match.group(2)
            try:
                value = json.loads(f'"{raw}"')
            except ValueError:
                continue
            if value.strip():
                kind = CONTACT_FIELDS.get(key, PiiKind.person)
                self.vault.token(kind, value)

    # ----------------------------------------------------------------- payload walk

    def _walk_json(self, value: JsonValue, hook: TextHook, register: bool) -> JsonValue:
        if isinstance(value, dict):
            pii = _is_pii_record(value)
            if register and pii:
                self._register(value)
            out: dict[str, JsonValue] = {}
            for key, item in value.items():
                if pii and isinstance(item, str) and item.strip() and (key in PII_FIELDS or key == "name"):
                    out[key] = self._field(value, key, item) if not register else item
                else:
                    out[key] = self._walk_json(item, hook, register)
            return out
        if isinstance(value, list):
            return [self._walk_json(item, hook, register) for item in value]
        if isinstance(value, str):
            return hook(value, True)
        return value

    def _json_text(self, text: str, hook: TextHook, register: bool) -> str:
        try:
            parsed: JsonValue = json.loads(text)
        except ValueError:
            if register:
                self._register_loose(text)
            return hook(text, True)
        if not isinstance(parsed, dict | list):
            return hook(text, True)
        return json.dumps(self._walk_json(parsed, hook, register), ensure_ascii=False)

    def _walk_message(
        self, message: Message, hook: TextHook, register: bool, tool_names: dict[str, str]
    ) -> Message:
        role = message.get("role")
        out = dict(message)
        content = message.get("content")
        if role == "tool" and isinstance(content, str):
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and tool_names.get(call_id) in NO_NER_TOOLS:
                out["content"] = self._json_text(content, lambda text, _: hook(text, False), register)
            else:
                out["content"] = self._json_text(content, hook, register)
        elif isinstance(content, str):
            out["content"] = hook(content, role != "system")
        elif isinstance(content, list):
            parts: list[JsonValue] = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    text = part["text"]
                    assert isinstance(text, str)
                    parts.append({**part, "text": hook(text, role != "system")})
                elif isinstance(part, dict) and part.get("type") == "file":
                    raise PiiMaskingError("native_document")
                else:
                    parts.append(part)
            out["content"] = parts
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            masked_calls: list[JsonValue] = []
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                arguments = function.get("arguments") if isinstance(function, dict) else None
                if isinstance(call, dict) and isinstance(function, dict) and isinstance(arguments, str):
                    masked_calls.append(
                        {
                            **call,
                            "function": {**function, "arguments": self._json_text(arguments, hook, register)},
                        }
                    )
                else:
                    masked_calls.append(call)
            out["tool_calls"] = masked_calls
        return out

    # ----------------------------------------------------------------- free text

    @staticmethod
    def _worth_masking(text: str) -> bool:
        return len(text) >= MIN_TEXT_CHARS and UUID_RE.fullmatch(text) is None

    def _candidates(self, text: str, people: list[Span]) -> list[_Candidate]:
        folded = fold(text)
        vault = self.vault
        found: list[_Candidate] = []
        for start, end, token in (self._known or vault.matcher()).find(text, folded):
            found.append(_Candidate(start, end, _RANKS["known"], lambda token=token: token))
        if self._directory is not None:
            directory = self._directory
            for start, end, ref in directory.find(text, folded):
                found.append(
                    _Candidate(start, end, _RANKS["directory"], lambda ref=ref: directory.resolve(ref, vault))
                )
        for span in pattern_spans(text):
            surface = text[span.start : span.end]
            found.append(
                _Candidate(
                    span.start, span.end, _RANKS["pattern"], lambda k=span.kind, s=surface: vault.token(k, s)
                )
            )
        for span in people:
            surface = text[span.start : span.end].strip(" \t.,;:!?\"'«»()")
            if len(surface) < 2:
                continue
            start = text.index(surface, span.start)
            found.append(
                _Candidate(
                    start,
                    start + len(surface),
                    _RANKS["ner"],
                    lambda s=surface: vault.token(PiiKind.person, s),
                )
            )
        return found

    def mask_text(self, text: str, people: list[Span]) -> str:
        if not self._worth_masking(text):
            return text
        blocked = bytearray(len(text))
        for start, end in protected_ranges(text):
            blocked[start:end] = b"\x01" * (end - start)
        chosen: list[tuple[int, int, _Candidate]] = []
        by_rank = sorted(self._candidates(text, people), key=lambda c: c.rank)
        for rank in sorted({c.rank for c in by_rank}):
            layer = [
                (c.start, c.end, c) for c in by_rank if c.rank == rank and not any(blocked[c.start : c.end])
            ]
            for start, end, candidate in select_longest(layer, len(text)):
                blocked[start:end] = b"\x01" * (end - start)
                chosen.append((start, end, candidate))
        if not chosen:
            return text
        chosen.sort(key=lambda c: c[0])
        tokens = [candidate.resolve() for _, _, candidate in chosen]
        pieces: list[str] = []
        cursor = 0
        for (start, end, _), token in zip(chosen, tokens, strict=True):
            pieces.extend((text[cursor:start], token))
            cursor = end
        pieces.append(text[cursor:])
        return "".join(pieces)

    async def _people(self, texts: list[str]) -> list[list[Span]]:
        if self._ner is None or not texts:
            return [[] for _ in texts]
        return await self._ner.detect(texts)

    # ----------------------------------------------------------------- public API

    async def mask_messages(self, messages: list[Message]) -> list[Message]:
        """A masked copy of the payload: structured fields are learned first, then every text is masked."""
        collected: list[tuple[str, bool]] = []

        def collect(text: str, use_ner: bool) -> str:
            collected.append((text, use_ner and self._worth_masking(text)))
            return text

        tool_names = _tool_names(messages)
        for message in messages:
            self._walk_message(message, collect, register=True, tool_names=tool_names)
        ner_texts = [text for text, use_ner in collected if use_ner]
        detected = iter(await self._people(ner_texts))
        people = [next(detected) if use_ner else [] for _, use_ner in collected]
        self._known = self.vault.matcher()
        try:
            masked = iter(
                [self.mask_text(text, spans) for (text, _), spans in zip(collected, people, strict=True)]
            )
        finally:
            self._known = None

        def apply(text: str, use_ner: bool) -> str:
            return next(masked)

        return [
            self._walk_message(message, apply, register=False, tool_names=tool_names) for message in messages
        ]

    def mask_outbound(self, text: str) -> str:
        """Text the model wrote for an external service (web search, URL): known values and formats only."""
        return self.mask_text(text, [])

    def unmask_text(self, text: str) -> str:
        return self.vault.unmask(text)

    def unmask_json_text(self, text: str) -> str:
        return self.vault.unmask_in_json(text)


async def redact_for_embedding(texts: list[str], ner: NerPool) -> list[str]:
    """Irreversible: personal data becomes a bare `[KIND]` placeholder; no map is kept."""
    people = await ner.detect(texts)
    out: list[str] = []
    for text, spans in zip(texts, people, strict=True):
        masker = PiiMasker(PiiVault(), None, None)
        masked = masker.mask_text(text, spans)
        out.append(re.sub(r"\[([A-Z]+)_\d+(?:\.[a-z]+)?\]", r"[\1]", masked))
    return out
