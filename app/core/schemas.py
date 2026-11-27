"""Shared wire-contract helpers (msgspec structs, pagination params)."""

from typing import Annotated, Generic, TypeVar

import msgspec
from litestar.params import Parameter

T = TypeVar("T")


class Schema(msgspec.Struct, kw_only=True):
    """Base for request/response contracts (snake_case on the wire)."""


class Page(Schema, Generic[T], kw_only=True):  # noqa: UP046
    items: list[T]
    total: int
    limit: int
    offset: int


Limit = Annotated[int, Parameter(ge=1, le=100, description="Page size (1..100)")]
Offset = Annotated[int, Parameter(ge=0, description="Offset (>=0)")]

NonEmptyStr255 = Annotated[str, msgspec.Meta(min_length=1, max_length=255)]
Name128 = Annotated[str, msgspec.Meta(min_length=1, max_length=128)]
OptText5000 = Annotated[str, msgspec.Meta(max_length=5000)] | None
Email = Annotated[str, msgspec.Meta(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Password = Annotated[
    str,
    msgspec.Meta(
        min_length=8,
        max_length=128,
        pattern=r"^(?=.*[A-Za-z])(?=.*\d).+$",
        description="At least 8 characters with letters and digits",
    ),
]
