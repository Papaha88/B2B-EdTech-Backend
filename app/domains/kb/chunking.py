"""Splitting lesson text into chunks of 500–800 tokens with a 100-token overlap."""

import math
import re

CHARS_PER_TOKEN = 3  # conservative for Russian text with BPE tokenizers
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) if text else 0


def _split_long(unit: str, max_tokens: int) -> list[str]:
    """Break a unit that does not fit into one chunk: by sentences, then by a hard character limit."""
    if estimate_tokens(unit) <= max_tokens:
        return [unit]
    pieces: list[str] = []
    current = ""
    limit = max_tokens * CHARS_PER_TOKEN
    for sentence in _SENTENCE_END.split(unit):
        while len(sentence) > limit:  # a single enormous "sentence" (table dump, no punctuation)
            if current:
                pieces.append(current)
                current = ""
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        pieces.append(current)
    return pieces


def _tail(text: str, overlap_tokens: int) -> str:
    """The last ~overlap_tokens of a chunk, cut at a word boundary, repeated at the start of the next one."""
    limit = overlap_tokens * CHARS_PER_TOKEN
    if overlap_tokens <= 0 or len(text) <= limit:
        return text if overlap_tokens > 0 else ""
    tail = text[-limit:]
    space = tail.find(" ")
    return tail[space + 1 :] if space != -1 else tail


def build_chunks(units: list[str], *, target_tokens: int, max_tokens: int, overlap_tokens: int) -> list[str]:
    """Pack text units (blocks, paragraphs) into chunks.

    A chunk is closed once it reaches `target_tokens` and never exceeds `max_tokens`; every chunk except
    the first starts with the tail of the previous one. A short lesson is a single (smaller) chunk.
    """
    pieces = [
        p for unit in units for p in _split_long(unit.strip(), max_tokens - overlap_tokens) if p.strip()
    ]
    chunks: list[str] = []
    current = ""
    fresh = 0  # tokens in `current` that are not overlap from the previous chunk
    for piece in pieces:
        tokens = estimate_tokens(piece)
        if current and estimate_tokens(current) + tokens > max_tokens:
            if fresh > 0:
                chunks.append(current)
                current = _tail(current, overlap_tokens)
            fresh = 0
        current = f"{current}\n\n{piece}".strip() if current else piece
        fresh += tokens
        if estimate_tokens(current) >= target_tokens:
            chunks.append(current)
            current, fresh = _tail(current, overlap_tokens), 0
    if current and fresh > 0:
        chunks.append(current)
    return chunks
