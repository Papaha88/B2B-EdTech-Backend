"""One-pass search of many known values (names, emails) in text: Aho-Corasick over case-folded text.

Multi-word values and emails match in any case; a single word matches only when capitalised in the text,
so a short surname does not swallow an ordinary lower-case word. Matches must sit on word boundaries.
"""

import re

import ahocorasick

MIN_WORD_CHARS = 3
_SPACES = re.compile(r"\s+")


def normalize(value: str) -> str:
    return _SPACES.sub(" ", value.strip()).casefold()


def fold(text: str) -> str:
    """Case-folded text of the same length (characters whose fold changes the length stay as they are)."""
    folded = text.casefold()
    if len(folded) == len(text):
        return folded
    return "".join(c if len(f := c.casefold()) != 1 else f for c in text)


def _single_word(key: str) -> bool:
    return " " not in key and "@" not in key


def matchable(key: str) -> bool:
    return bool(key) and (not _single_word(key) or len(key) >= MIN_WORD_CHARS)


class Matcher:
    """Finds keys of `values` in text; returns (start, end, value) without overlaps, longest first."""

    def __init__(self, values: dict[str, str]) -> None:
        self._automaton: ahocorasick.Automaton | None = None
        keys = [key for key in values if matchable(key)]
        if keys:
            automaton = ahocorasick.Automaton()
            for key in keys:
                automaton.add_word(key, (key, values[key]))
            automaton.make_automaton()
            self._automaton = automaton

    def find(self, text: str, folded: str) -> list[tuple[int, int, str]]:
        if self._automaton is None:
            return []
        found: list[tuple[int, int, str]] = []
        for last, (key, value) in self._automaton.iter(folded):
            start, end = last - len(key) + 1, last + 1
            if start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
                continue
            if end < len(text) and (text[end].isalnum() or text[end] == "_"):
                continue
            if _single_word(key) and not text[start].isupper():
                continue
            found.append((start, end, value))
        return select_longest(found, len(text))


def select_longest[T](spans: list[tuple[int, int, T]], length: int) -> list[tuple[int, int, T]]:
    """Non-overlapping subset preferring longer spans (then earlier ones), in text order."""
    occupied = bytearray(length)
    taken: list[tuple[int, int, T]] = []
    for span in sorted(spans, key=lambda s: (s[0] - s[1], s[0])):
        start, end = span[0], span[1]
        if not any(occupied[start:end]):
            occupied[start:end] = b"\x01" * (end - start)
            taken.append(span)
    return sorted(taken, key=lambda s: s[0])
