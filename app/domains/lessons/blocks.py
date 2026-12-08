"""Typed lesson blocks: payload validation/normalisation, answer-key stripping, answer checking."""

import uuid
from typing import Any
from urllib.parse import urlparse

import nh3

from app.core.errors import ValidationError, field_error
from app.core.sanitize import sanitize_html
from app.db.base import QUESTION_TYPES, BlockType

ANSWER_KEYS = frozenset({"correct_option_key", "correct_option_keys", "correct_pairs"})
VIDEO_HOSTS = {"youtube.com": "youtube", "youtu.be": "youtube", "vimeo.com": "vimeo", "rutube.ru": "rutube"}
MAX_TEXT = 50_000


def _fail(code: str, detail: str, field: str = "payload") -> ValidationError:
    return ValidationError(detail, errors=[field_error(field, code, detail)])


def _plain(value: Any, field: str, code: str, max_len: int = 1000, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise _fail(code, f"{field} must be a string", f"payload.{field}")
    cleaned = nh3.clean(value, tags=set()).strip()
    if required and not cleaned:
        raise _fail(code, f"{field} must not be empty", f"payload.{field}")
    if len(cleaned) > max_len:
        raise _fail(code, f"{field} is too long", f"payload.{field}")
    return cleaned


def _rich(value: Any, field: str, code: str = "INVALID_CONTENT") -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(code, f"{field} must be a non-empty string", f"payload.{field}")
    if len(value) > MAX_TEXT:
        raise _fail(code, f"{field} is too long", f"payload.{field}")
    cleaned = sanitize_html(value)
    if not cleaned:
        raise _fail(code, f"{field} must not be empty", f"payload.{field}")
    return cleaned


def _options(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or not 2 <= len(raw) <= 10:
        raise _fail("INVALID_OPTIONS", "options must contain 2..10 entries", "payload.options")
    result: dict[str, str] = {}
    for key, label in raw.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            raise _fail("INVALID_OPTIONS", "option keys must be non-empty strings", "payload.options")
        result[key.strip()] = _plain(label, "options", "INVALID_OPTIONS", 1000) or ""
    if len(result) != len(raw):
        raise _fail("INVALID_OPTIONS", "option keys must be unique", "payload.options")
    return result


def _items(raw: Any, field: str) -> list[dict[str, str]]:
    if not isinstance(raw, list) or not 2 <= len(raw) <= 10:
        raise _fail("INVALID_MATCHING_ITEMS", f"{field} must contain 2..10 items", f"payload.{field}")
    items: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str) or not item["key"].strip():
            raise _fail("INVALID_MATCHING_ITEMS", f"{field} items need key and label", f"payload.{field}")
        items.append(
            {
                "key": item["key"].strip(),
                "label": _plain(item.get("label"), field, "INVALID_MATCHING_ITEMS") or "",
            }
        )
    if len({i["key"] for i in items}) != len(items):
        raise _fail("INVALID_MATCHING_ITEMS", f"{field} keys must be unique", f"payload.{field}")
    return items


def _asset_id(raw_id: object) -> str:
    try:
        canonical = str(uuid.UUID(str(raw_id)))
    except ValueError:
        raise _fail("INVALID_ASSET_ID", "asset_id must be a UUID", "payload.asset_id") from None
    if canonical != str(raw_id).lower():
        raise _fail("INVALID_ASSET_ID", "asset_id must be a canonical UUID", "payload.asset_id")
    return canonical


def video_provider(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for allowed, provider in VIDEO_HOSTS.items():
        if host == allowed or host.endswith("." + allowed):
            return provider
    return None


def validate_block(block_type: str, payload: Any) -> tuple[BlockType, dict[str, Any]]:
    try:
        kind = BlockType(block_type)
    except ValueError:
        raise _fail("UNSUPPORTED_BLOCK_TYPE", f"Unsupported block type: {block_type}", "type") from None
    if not isinstance(payload, dict):
        raise _fail("INVALID_PAYLOAD", "payload must be an object")

    match kind:
        case BlockType.text:
            return kind, {"content": _rich(payload.get("content"), "content")}
        case BlockType.image:
            alt = _plain(payload.get("alt"), "alt", "INVALID_ALT", 500, required=False)
            return kind, {"asset_id": _asset_id(payload.get("asset_id")), "alt": alt}
        case BlockType.video_file:
            return kind, {"asset_id": _asset_id(payload.get("asset_id"))}
        case BlockType.video_link:
            url = payload.get("url")
            parsed = urlparse(url) if isinstance(url, str) else None
            if parsed is None or parsed.scheme != "https" or not parsed.hostname or len(url) > 2048:
                raise _fail("UNSAFE_URL", "Video URL must be an https URL", "payload.url")
            if video_provider(url) is None:
                raise _fail(
                    "PROVIDER_NOT_ALLOWED", "Only YouTube, Vimeo and Rutube links are allowed", "payload.url"
                )
            return kind, {"url": url}
        case BlockType.question_single:
            options = _options(payload.get("options"))
            correct = payload.get("correct_option_key")
            if not isinstance(correct, str) or correct not in options:
                raise _fail(
                    "INVALID_CORRECT_KEY",
                    "correct_option_key must be one of options",
                    "payload.correct_option_key",
                )
            return kind, {
                "prompt": _rich(payload.get("prompt"), "prompt", "INVALID_PROMPT"),
                "options": options,
                "correct_option_key": correct,
            }
        case BlockType.question_multiple:
            options = _options(payload.get("options"))
            correct = payload.get("correct_option_keys")
            if (
                not isinstance(correct, list)
                or not correct
                or not all(isinstance(k, str) for k in correct)
                or len(set(correct)) != len(correct)
                or not set(correct) <= options.keys()
            ):
                raise _fail(
                    "INVALID_CORRECT_KEYS",
                    "correct_option_keys must be a non-empty unique subset of options",
                    "payload.correct_option_keys",
                )
            return kind, {
                "prompt": _rich(payload.get("prompt"), "prompt", "INVALID_PROMPT"),
                "options": options,
                "correct_option_keys": sorted(correct),
                "scoring_policy": "exact_set_v1",
            }
        case BlockType.question_matching:
            left = _items(payload.get("left_items"), "left_items")
            right = _items(payload.get("right_items"), "right_items")
            if len(left) != len(right):
                raise _fail("INVALID_MATCHING_ITEMS", "left_items and right_items must have equal length")
            pairs = payload.get("correct_pairs")
            left_keys = {i["key"] for i in left}
            right_keys = {i["key"] for i in right}
            if (
                not isinstance(pairs, dict)
                or set(pairs.keys()) != left_keys
                or not all(isinstance(v, str) for v in pairs.values())
                or set(pairs.values()) != right_keys
                or len(set(pairs.values())) != len(pairs)
            ):
                raise _fail(
                    "INVALID_CORRECT_PAIRS",
                    "correct_pairs must be a full one-to-one mapping",
                    "payload.correct_pairs",
                )
            return kind, {
                "prompt": _rich(payload.get("prompt"), "prompt", "INVALID_PROMPT"),
                "left_items": left,
                "right_items": right,
                "correct_pairs": dict(pairs),
                "matching_policy": "one_to_one_v1",
            }
        case BlockType.definition_card:
            return kind, {
                "term": _plain(payload.get("term"), "term", "INVALID_TERM", 500),
                "definition": _rich(payload.get("definition"), "definition", "INVALID_DEFINITION"),
            }
    raise _fail("UNSUPPORTED_BLOCK_TYPE", f"Unsupported block type: {block_type}", "type")  # pragma: no cover


def strip_answer_keys(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in ANSWER_KEYS}


def is_question(block_type: str) -> bool:
    return block_type in QUESTION_TYPES


def estimate_duration(blocks: list[tuple[str, dict[str, Any]]]) -> int:
    total = 0.0
    for block_type, payload in blocks:
        if block_type == BlockType.text:
            total += len(payload.get("content") or "") / 15
        elif block_type in QUESTION_TYPES:
            total += 30
        elif block_type == BlockType.definition_card:
            total += 10
        elif block_type == BlockType.image:
            total += 5
    return max(60, int(total))


def check_answer(block_type: str, payload: dict[str, Any], answer: Any) -> bool | None:
    """Validate the answer format and grade it. Non-question blocks return None ("viewed")."""
    if block_type not in QUESTION_TYPES:
        return None
    if not isinstance(answer, dict):
        raise _fail("INVALID_ANSWER", "answer_payload must be an object", "answer_payload")
    options = payload.get("options") or {}
    if block_type == BlockType.question_single:
        key = answer.get("option_key")
        if set(answer.keys()) != {"option_key"} or not isinstance(key, str) or key not in options:
            raise _fail(
                "INVALID_OPTION_KEY", "option_key must be one of the options", "answer_payload.option_key"
            )
        return key == payload.get("correct_option_key")
    if block_type == BlockType.question_multiple:
        keys = answer.get("option_keys")
        if (
            set(answer.keys()) != {"option_keys"}
            or not isinstance(keys, list)
            or not keys
            or not all(isinstance(k, str) for k in keys)
            or len(set(keys)) != len(keys)
            or not set(keys) <= options.keys()
        ):
            raise _fail(
                "INVALID_OPTION_KEYS",
                "option_keys must be a non-empty unique subset of options",
                "answer_payload.option_keys",
            )
        return set(keys) == set(payload.get("correct_option_keys") or [])
    # matching
    pairs = answer.get("pairs")
    left_keys = {i["key"] for i in payload.get("left_items") or []}
    right_keys = {i["key"] for i in payload.get("right_items") or []}
    if set(answer.keys()) != {"pairs"} or not isinstance(pairs, list):
        raise _fail("INVALID_PAIRS", "pairs must be a list", "answer_payload.pairs")
    mapping: dict[str, str] = {}
    used_right: set[str] = set()
    for pair in pairs:
        if not isinstance(pair, dict) or set(pair.keys()) != {"left_key", "right_key"}:
            raise _fail("INVALID_PAIRS", "each pair needs left_key and right_key", "answer_payload.pairs")
        lk, rk = pair["left_key"], pair["right_key"]
        if lk not in left_keys or rk not in right_keys:
            raise _fail("INVALID_PAIRS", "unknown matching item key", "answer_payload.pairs")
        if lk in mapping or rk in used_right:
            raise _fail("DUPLICATE_PAIR_ITEMS", "each item must be used exactly once", "answer_payload.pairs")
        mapping[lk] = rk
        used_right.add(rk)
    if set(mapping.keys()) != left_keys:
        raise _fail("INVALID_PAIRS", "a pair is required for every left item", "answer_payload.pairs")
    return mapping == (payload.get("correct_pairs") or {})
