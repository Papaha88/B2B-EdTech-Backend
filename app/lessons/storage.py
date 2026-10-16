"""Local filesystem storage for lesson image assets."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from app.api.errors import ValidationError
from app.infrastructure.config import get_settings

IMAGE_FORMATS: dict[bytes, tuple[str, str]] = {
    b"\x89PNG\r\n\x1a\n": ("image/png", ".png"),
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
    b"GIF87a": ("image/gif", ".gif"),
    b"GIF89a": ("image/gif", ".gif"),
    b"RIFF": ("image/webp", ".webp"),
}


def identify_image(content: bytes) -> tuple[str, str]:
    for signature, image_type in IMAGE_FORMATS.items():
        if content.startswith(signature):
            if image_type[0] == "image/webp" and content[8:12] != b"WEBP":
                break
            return image_type
    raise ValidationError(
        "Unsupported image format",
        errors=[{"field": "file", "code": "UNSUPPORTED_IMAGE_FORMAT"}],
    )


def image_metadata(content: bytes) -> tuple[str, str, str]:
    mime_type, extension = identify_image(content)
    key = f"{uuid.uuid4().hex}{extension}"
    return key, mime_type, hashlib.sha256(content).hexdigest()


async def store_image(storage_key: str, content: bytes) -> None:
    destination = Path(get_settings().lesson_image_storage_path) / storage_key
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)


async def read_image(storage_key: str) -> bytes:
    source = Path(get_settings().lesson_image_storage_path) / storage_key
    try:
        return source.read_bytes()
    except FileNotFoundError as exc:
        from app.api.errors import NotFoundError

        raise NotFoundError("Image not found") from exc


async def delete_image(storage_key: str) -> None:
    source = Path(get_settings().lesson_image_storage_path) / storage_key
    source.unlink(missing_ok=True)