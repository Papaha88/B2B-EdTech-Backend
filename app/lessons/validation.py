"""Block payload validation and MDX/URL sanitization."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import urlparse

import bleach

from app.api.errors import ValidationError

ALLOWED_TAGS = [
    "p", "br", "strong", "em", "ul", "ol", "li",
    "h1", "h2", "h3", "h4", "blockquote", "code", "pre", "a",
]
ALLOWED_ATTRIBUTES = {"a": ["href", "title"]}
ALLOWED_VIDEO_HOSTS_SUFFIXES = (
    "youtube.com", "youtu.be", "vimeo.com", "rutube.ru",
)
ALLOWED_VIDEO_PROTOCOLS = {"https"}


def sanitize_mdx(content: str) -> str:
    """Server-side sanitization: only a safe HTML/markdown subset is allowed."""
    return bleach.clean(content, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES, strip=True)


def validate_video_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_VIDEO_PROTOCOLS:
        raise ValidationError(
            "Video URL protocol is not allowed",
            errors=[{"field": "url", "code": "UNSAFE_URL"}],
        )
    host = (parsed.hostname or "").lower()
    if not host or not any(
        host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_VIDEO_HOSTS_SUFFIXES
    ):
        raise ValidationError(
            "Video provider is not allowed",
            errors=[{"field": "url", "code": "PROVIDER_NOT_ALLOWED"}],
        )
    return url


def validate_block_payload(block_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize payload for a block type. Returns a safe copy."""
    if block_type == "text":
        content = payload.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValidationError(
                "Text block requires content",
                errors=[{"field": "content", "code": "REQUIRED_FIELD_MISSING"}],
            )
        return {"content": sanitize_mdx(content)}

    if block_type == "image":
        asset_id = payload.get("asset_id")
        alt = payload.get("alt", "")
        if not isinstance(asset_id, str):
            raise ValidationError(
                "Image block requires a valid asset_id",
                errors=[{"field": "asset_id", "code": "INVALID_ASSET_ID"}],
            )
        try:
            valid_uuid = str(uuid.UUID(asset_id))
        except (ValueError, AttributeError):
            valid_uuid = ""
        if valid_uuid != asset_id.lower():
            raise ValidationError(
                "Image block requires a valid asset_id",
                errors=[{"field": "asset_id", "code": "INVALID_ASSET_ID"}],
            )
        return {"asset_id": asset_id, "alt": sanitize_mdx(str(alt))}

    if block_type == "video_link":
        url = payload.get("url")
        if not isinstance(url, str):
            raise ValidationError(
                "Video block requires url",
                errors=[{"field": "url", "code": "REQUIRED_FIELD_MISSING"}],
            )
        return {"url": validate_video_url(url)}

    if block_type == "question_single":
        prompt = payload.get("prompt")
        options = payload.get("options")
        correct = payload.get("correct_option_key")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValidationError(
                "Question requires a prompt",
                errors=[{"field": "prompt", "code": "REQUIRED_FIELD_MISSING"}],
            )
        if (
            not isinstance(options, dict)
            or not (2 <= len(options) <= 10)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in options.items())
        ):
            raise ValidationError(
                "Question requires 2-10 text options keyed by option key",
                errors=[{"field": "options", "code": "INVALID_OPTIONS"}],
            )
        if correct not in options:
            raise ValidationError(
                "correct_option_key must be one of the option keys",
                errors=[{"field": "correct_option_key", "code": "INVALID_CORRECT_KEY"}],
            )
        return {
            "prompt": sanitize_mdx(prompt),
            "options": {k: sanitize_mdx(v) for k, v in options.items()},
            "correct_option_key": correct,
        }

    if block_type == "definition_card":
        term = payload.get("term")
        definition = payload.get("definition")
        if not isinstance(term, str) or not term.strip():
            raise ValidationError(
                "Definition card requires a term",
                errors=[{"field": "term", "code": "REQUIRED_FIELD_MISSING"}],
            )
        if not isinstance(definition, str) or not definition.strip():
            raise ValidationError(
                "Definition card requires a definition",
                errors=[{"field": "definition", "code": "REQUIRED_FIELD_MISSING"}],
            )
        return {"term": sanitize_mdx(term), "definition": sanitize_mdx(definition)}

    raise ValidationError(
        f"Unsupported block type: {block_type}",
        errors=[{"field": "type", "code": "UNSUPPORTED_BLOCK_TYPE"}],
    )


def strip_correct_answers(payload: dict[str, Any], block_type: str) -> dict[str, Any]:
    """Player view: remove the correct answer from question payloads."""
    if block_type != "question_single":
        return payload
    safe = dict(payload)
    safe.pop("correct_option_key", None)
    return safe


# Deterministic duration estimation (versioned formula v1)
_SECONDS_PER_CHAR = 1 / 15  # ~900 chars/min reading speed
_SECONDS_PER_QUESTION = 30
_SECONDS_PER_DEFINITION = 10
_SECONDS_PER_IMAGE = 5


def estimate_duration(blocks: list[dict[str, Any]]) -> int:
    """Deterministic, versioned formula for auto-calculated lesson duration."""
    total = 0.0
    for block in blocks:
        if block["type"] == "text":
            total += len(block["payload"].get("content", "")) * _SECONDS_PER_CHAR
        elif block["type"] == "question_single":
            total += _SECONDS_PER_QUESTION
        elif block["type"] == "definition_card":
            total += _SECONDS_PER_DEFINITION
        elif block["type"] == "image":
            total += _SECONDS_PER_IMAGE
    return int(total) or 60
