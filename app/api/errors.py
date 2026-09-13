"""Domain exceptions mapped to the unified error format."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base for all application errors with a stable API representation."""

    status_code: int = 400
    code: str = "APP_ERROR"
    title: str = "Application error"

    def __init__(
        self,
        detail: str | None = None,
        *,
        errors: list[dict[str, str]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.detail = detail or self.title
        self.errors = errors or []
        self.extra = extra or {}
        super().__init__(self.detail)


class ValidationError(AppError):
    status_code = 422
    code = "VALIDATION_ERROR"
    title = "Validation error"


class AuthenticationError(AppError):
    status_code = 401
    code = "AUTHENTICATION_ERROR"
    title = "Authentication failed"


class AuthorizationError(AppError):
    status_code = 403
    code = "FORBIDDEN"
    title = "Access denied"


class NotFoundError(AppError):
    """Uniform 404 that does not reveal cross-tenant object existence."""
    status_code = 404
    code = "NOT_FOUND"
    title = "Resource not found"


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"
    title = "Conflict with current state"


class RateLimitError(AppError):
    status_code = 429
    code = "RATE_LIMITED"
    title = "Too many requests"
