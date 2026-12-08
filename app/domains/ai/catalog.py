"""Model catalog (config/ai_models.toml): which models exist and which inputs they accept."""

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import msgspec

from app.config import get_settings
from app.core.errors import ValidationError, field_error


class ModelSpec(msgspec.Struct, kw_only=True, frozen=True):
    id: str
    name: str = ""
    supports_images: bool = False
    supports_documents: bool = False
    supports_tools: bool = True
    document_mode: Literal["text", "native"] = "text"
    temperature: float | None = None
    max_output_tokens: int | None = None
    extra_body: dict[str, Any] = {}
    stream: bool = True
    stream_usage: bool = True

    @property
    def display_name(self) -> str:
        return self.name or self.id


class ModelCatalog(msgspec.Struct, kw_only=True, frozen=True):
    default_model: str
    models: list[ModelSpec]

    def __post_init__(self) -> None:
        ids = [m.id for m in self.models]
        if not ids:
            raise ValueError("AI model catalog must contain at least one model")
        if len(set(ids)) != len(ids):
            raise ValueError("AI model ids must be unique")
        if self.default_model not in ids:
            raise ValueError(f"default_model {self.default_model!r} is not listed in models")

    def get(self, model_id: str | None) -> ModelSpec:
        wanted = model_id or self.default_model
        for model in self.models:
            if model.id == wanted:
                return model
        raise ValidationError(
            f"Unknown model: {wanted}",
            errors=[field_error("model", "UNKNOWN_MODEL", f"Unknown model: {wanted}")],
        )


DEFAULT_CATALOG = ModelCatalog(
    default_model="gpt-6-luna",
    models=[
        ModelSpec(id="gpt-6-luna", name="GPT-6 Luna", supports_images=True, supports_documents=True),
        ModelSpec(id="glm-5.3", name="GLM-5.3", supports_documents=True),
        ModelSpec(id="deepseek-v4.1-flash-1017", name="DeepSeek V4.1 Flash", supports_documents=True),
    ],
)


def parse_catalog(raw: bytes) -> ModelCatalog:
    return msgspec.toml.decode(raw, type=ModelCatalog)


@dataclass(slots=True)
class _Cache:
    path: str | None = None
    mtime: float | None = None
    catalog: ModelCatalog | None = None


_cache = _Cache()
_lock = threading.Lock()


def get_catalog() -> ModelCatalog:
    """Load the catalog file, re-reading it whenever it changes. Missing file -> built-in defaults."""
    path = get_settings().ai_models_file
    try:
        mtime = os.stat(path).st_mtime
    except FileNotFoundError:
        return DEFAULT_CATALOG
    with _lock:
        if _cache.catalog is None or _cache.path != path or _cache.mtime != mtime:
            _cache.catalog = parse_catalog(Path(path).read_bytes())
            _cache.path, _cache.mtime = path, mtime
        return _cache.catalog
