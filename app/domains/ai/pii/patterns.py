"""Regular-expression detectors of structured personal data (with checksums where the format has one)."""

import re
from collections.abc import Callable, Iterator

from app.domains.ai.pii.types import PiiKind, Span

KINDS = "|".join(kind.value for kind in PiiKind)
TOKEN_RE = re.compile(rf"\[(?:{KINDS})_\d{{1,6}}(?:\.(?:first|last|middle))?\]")
PLACEHOLDER_RE = re.compile(rf"\[(?:{KINDS})\]")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}(?![\w-])")
_PHONE_RU = re.compile(r"(?<![\w+])(?:\+7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")
_PHONE_INTL = re.compile(r"(?<![\w+])\+(?!7)\d{1,3}(?:[\s\-()]*\d){7,12}(?!\d)")
_SNILS = re.compile(r"(?<![\d-])\d{3}-\d{3}-\d{3}[\s-]\d{2}(?![\d-])")
_SNILS_CONTEXT = re.compile(r"(?i)снилс[\s:№#-]*(\d{11})(?!\d)")
_INN = re.compile(r"(?i)(?<![^\W\d_])инн[\s:№#-]*(\d{12}|\d{10})(?!\d)")
_PASSPORT = re.compile(r"(?i)паспорт[^\d\n]{0,40}?(\d{2}\s?\d{2})[\s№-]*(?:номер\s*)?(\d{6})(?!\d)")
_CARD = re.compile(r"(?<![\d-])[2-6]\d{3}(?:[ -]?\d{4}){2}[ -]?\d{1,7}(?![\d-])")


def _digits(value: str) -> list[int]:
    return [int(c) for c in value if c.isdigit()]


def _snils_valid(value: str) -> bool:
    digits = _digits(value)
    if len(digits) != 11:
        return False
    total = sum(d * (9 - i) for i, d in enumerate(digits[:9]))
    expected = total if total < 100 else 0 if total in (100, 101) else total % 101 % 100
    return expected == digits[9] * 10 + digits[10]


def _inn_valid(value: str) -> bool:
    digits = _digits(value)

    def check(weights: tuple[int, ...]) -> int:
        return sum(w * d for w, d in zip(weights, digits, strict=False)) % 11 % 10

    if len(digits) == 10:
        return check((2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[9]
    if len(digits) == 12:
        first = check((7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
        second = check((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
        return first == digits[10] and second == digits[11]
    return False


def _luhn_valid(value: str) -> bool:
    digits = _digits(value)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _phone_valid(value: str) -> bool:
    return 10 <= len(_digits(value)) <= 15


type _Detector = tuple[PiiKind, re.Pattern[str], int, Callable[[str], bool] | None]

_DETECTORS: tuple[_Detector, ...] = (
    (PiiKind.email, _EMAIL, 0, None),
    (PiiKind.passport, _PASSPORT, -1, None),
    (PiiKind.inn, _INN, 1, _inn_valid),
    (PiiKind.snils, _SNILS, 0, _snils_valid),
    (PiiKind.snils, _SNILS_CONTEXT, 1, _snils_valid),
    (PiiKind.card, _CARD, 0, _luhn_valid),
    (PiiKind.phone, _PHONE_RU, 0, _phone_valid),
    (PiiKind.phone, _PHONE_INTL, 0, _phone_valid),
)


def protected_ranges(text: str) -> list[tuple[int, int]]:
    """Identifiers the agent needs for actions and labels that are already masked."""
    ranges = [m.span() for m in UUID_RE.finditer(text)]
    ranges.extend(m.span() for m in TOKEN_RE.finditer(text))
    ranges.extend(m.span() for m in PLACEHOLDER_RE.finditer(text))
    return ranges


def _matches(text: str) -> Iterator[Span]:
    for kind, pattern, group, validate in _DETECTORS:
        for match in pattern.finditer(text):
            if group == -1:
                start, end = match.start(1), match.end(2)
            else:
                start, end = match.span(group)
            if validate is None or validate(text[start:end]):
                yield Span(kind, start, end)


def pattern_spans(text: str) -> list[Span]:
    return list(_matches(text))
