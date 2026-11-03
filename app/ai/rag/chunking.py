"""Turning a lesson version into text, and text into overlapping chunks.

What is indexed (docs/AGENTS.md §26): title and description, text blocks,
definition cards, test questions with their options. Never the answer keys —
the index serves employees as well as admins, so nothing in it may reveal which
option is right. External video contributes nothing beyond the lesson title and
description: a link is not a transcript, and the model must not appear to have
watched it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable

from app.ai.learner import html_to_text

MIN_CHUNK_TOKENS = 500
MAX_CHUNK_TOKENS = 800


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (no tokenizer download): ~4 characters per token per word."""
    return sum(max(1, -(-len(word) // 4)) for word in text.split())


def render_block(block_type: str, payload: dict[str, Any]) -> str:
    """Searchable text of one block; empty for blocks that contribute nothing."""
    if block_type == "text":
        return html_to_text(str(payload.get("content", "")))
    if block_type == "definition_card":
        term = html_to_text(str(payload.get("term", "")))
        definition = html_to_text(str(payload.get("definition", "")))
        return f"{term} — {definition}"
    if block_type in {"question_single", "question_multiple"}:
        options = payload.get("options", {})
        listing = "; ".join(
            f"{key}) {html_to_text(str(label))}" for key, label in sorted(options.items())
        )
        kind = "несколько ответов" if block_type == "question_multiple" else "один ответ"
        return f"Вопрос теста ({kind}): {html_to_text(str(payload.get('prompt', '')))}\nВарианты: {listing}"
    if block_type == "question_matching":
        left = "; ".join(html_to_text(str(i.get("label", ""))) for i in payload.get("left_items", []))
        # Sorted: authors often enter pairs in matching order, which would leak the key.
        right = "; ".join(sorted(html_to_text(str(i.get("label", ""))) for i in payload.get("right_items", [])))
        return (
            f"Вопрос теста на сопоставление: {html_to_text(str(payload.get('prompt', '')))}\n"
            f"Элементы: {left}\nСоответствия (в произвольном порядке): {right}"
        )
    if block_type == "image":
        alt = html_to_text(str(payload.get("alt", "")))
        return f"Изображение: {alt}" if alt else ""
    return ""  # video_link and anything unknown


def render_document(
    *, title: str, description: str | None, blocks: Iterable[tuple[str, dict[str, Any]]]
) -> str:
    """The whole lesson version as one searchable text (blocks in order)."""
    parts = [title.strip()]
    if description and description.strip():
        parts.append(description.strip())
    parts += [t for t in (render_block(bt, p).strip() for bt, p in blocks) if t]
    return "\n\n".join(parts)


@dataclass(frozen=True)
class Unit:
    text: str
    tokens: int
    sep: str  # what joined it to the previous unit


_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def _units(text: str, limit: int) -> list[Unit]:
    units: list[Unit] = []
    for p_index, paragraph in enumerate(re.split(r"\n\s*\n", text.strip())):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        first = True
        for sentence in _SENTENCE_END.split(paragraph):
            sentence = sentence.strip()
            if not sentence:
                continue
            pieces = [sentence]
            if estimate_tokens(sentence) > limit:  # no punctuation: cut by words
                pieces, current = [], []
                for word in sentence.split():
                    current.append(word)
                    if estimate_tokens(" ".join(current)) >= limit:
                        pieces.append(" ".join(current))
                        current = []
                if current:
                    pieces.append(" ".join(current))
            for piece in pieces:
                sep = "" if not units else ("\n\n" if first and p_index > 0 else " ")
                units.append(Unit(piece, estimate_tokens(piece), sep))
                first = False
    return units


def _join(units: list[Unit]) -> str:
    return "".join((u.sep if i else "") + u.text for i, u in enumerate(units))


def chunk_text(
    text: str, *, target: int = 650, overlap: int = 100, max_tokens: int = MAX_CHUNK_TOKENS
) -> list[str]:
    """Split ``text`` into chunks of ~``target`` tokens (500-800 while there is text),
    each starting with up to ``overlap`` tokens repeated from the previous one.
    """
    units = _units(text, min(target, max_tokens))
    if not units:
        return []
    chunks: list[str] = []
    current: list[Unit] = []
    total = 0
    fresh = 0  # units in `current` not yet emitted in any chunk

    def emit() -> None:
        nonlocal current, total, fresh
        chunks.append(_join(current))
        carried: list[Unit] = []
        carried_tokens = 0
        for unit in reversed(current):
            if carried_tokens + unit.tokens > overlap:
                break
            carried.insert(0, unit)
            carried_tokens += unit.tokens
        current, total, fresh = carried, carried_tokens, 0

    for unit in units:
        fits_target = total + unit.tokens <= target
        # a short chunk may grow towards the maximum instead of ending under the minimum
        fills_minimum = total < MIN_CHUNK_TOKENS and total + unit.tokens <= max_tokens
        if current and fresh and not (fits_target or fills_minimum):
            emit()
            if total + unit.tokens > max_tokens:  # carried overlap would overflow
                current, total = [], 0
        current.append(unit)
        total += unit.tokens
        fresh += 1
    if fresh:
        chunks.append(_join(current))
    return chunks


def content_hash(document: str, *, signature: str, target: int, overlap: int) -> str:
    """Identity of what an index entry was built from (text + how it was split/embedded)."""
    raw = f"{signature}\x00{target}\x00{overlap}\x00{document}"
    return hashlib.sha256(raw.encode()).hexdigest()
