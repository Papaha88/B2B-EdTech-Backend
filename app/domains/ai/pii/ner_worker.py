"""Code that runs inside NER worker processes: CPU-bound models (~200 MB in RAM) never run on an event loop.
Imports nothing from the application.

Two detectors are combined:
- NER (natasha/slovnet) finds names by context, including foreign ones;
- morphology (pymorphy3: first name / surname / patronymic grammemes) finds runs of capitalised words that
  form a name where NER loses context (e.g. "Пишите Мария Сидорова: ..."), and trims words NER glued to a
  name ("Добавь Петрова Ивана" -> "Петрова Ивана").
"""

import re
from functools import lru_cache

import pymorphy3
from natasha import NewsEmbedding, NewsNERTagger

NAME_TAGS = frozenset({"Name", "Surn", "Patr"})
MIN_SCORE = 0.05
_WORD = re.compile(r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?")
_GAP = re.compile(r"[ \t]{1,2}")

_tagger: NewsNERTagger | None = None
_morph: pymorphy3.MorphAnalyzer | None = None


def load() -> None:
    global _tagger, _morph
    _tagger = NewsNERTagger(NewsEmbedding())
    _morph = pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=100_000)
def _name_tags(word: str) -> frozenset[str]:
    assert _morph is not None
    tags: set[str] = set()
    for parse in _morph.parse(word):
        if parse.score >= MIN_SCORE:
            tags.update(NAME_TAGS & set(parse.tag.grammemes))
    return frozenset(tags)


def _is_name(tags: list[frozenset[str]]) -> bool:
    found = frozenset().union(*tags)
    return len(tags) >= 2 and (
        "Name" in found and bool(found & {"Surn", "Patr"}) or {"Surn", "Patr"} <= found
    )


def _morph_people(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    run: list[re.Match[str]] = []

    def close() -> None:
        tags = [_name_tags(m.group()) for m in run]
        if all(tags) and _is_name(tags):
            spans.append((run[0].start(), run[-1].end()))

    for word in _WORD.finditer(text):
        joined = bool(run) and _GAP.fullmatch(text, run[-1].end(), word.start()) is not None
        if not _name_tags(word.group()):
            if run:
                close()
            run = []
            continue
        if run and not joined:
            close()
            run = []
        run.append(word)
    if run:
        close()
    return spans


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    """Drop leading capitalised words that cannot be part of a name when the rest still is one."""
    words = list(_WORD.finditer(text, start, end))
    while len(words) > 1 and not _name_tags(words[0].group()) and _name_tags(words[1].group()):
        words.pop(0)
        start = words[0].start()
    return start, end


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _ner(texts: list[str]) -> list[list[tuple[int, int]]]:
    """Batched inference; every text is tagged on its own, so neighbouring texts never change the result."""
    assert _tagger is not None
    return [
        [_trim(text, span.start, span.stop) for span in markup.spans if span.type == "PER"]
        for text, markup in zip(texts, _tagger.map(texts), strict=True)
    ]


def detect_people(texts: list[str]) -> list[list[tuple[int, int]]]:
    """Character ranges of person names in every text."""
    if _tagger is None or _morph is None:
        load()
    return [_merge(spans + _morph_people(text)) for text, spans in zip(texts, _ner(texts), strict=True)]
