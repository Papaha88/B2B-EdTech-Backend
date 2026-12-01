"""Transport-independent domain errors and their HTTP (problem+json-like) mapping."""

import logging
from typing import Any

from litestar import MediaType, Request, Response
from litestar.exceptions import (
    HTTPException,
    MethodNotAllowedException,
    NotAuthorizedException,
    NotFoundException,
    PermissionDeniedException,
    TooManyRequestsException,
    ValidationException,
)
from sqlalchemy.exc import IntegrityError

from app.core.request_context import current_request_id

logger = logging.getLogger("app.errors")

ERROR_TYPE_BASE = "https://api.edtech.local/errors/"


def field_error(field: str | None, code: str, message: str | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"field": field, "code": code}
    if message:
        err["message"] = message
    return err


class AppError(Exception):
    status_code: int = 400
    code: str = "BAD_REQUEST"
    title: str = "Bad request"

    def __init__(
        self,
        detail: str | None = None,
        *,
        code: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        status_code: int | None = None,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.detail = detail or self.title
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.errors = errors or []
        self.extra = extra or {}
        self.headers = headers
        super().__init__(self.detail)


class AuthenticationError(AppError):
    status_code = 401
    code = "AUTHENTICATION_ERROR"
    title = "Authentication failed"


class ForbiddenError(AppError):
    status_code = 403
    code = "FORBIDDEN"
    title = "Forbidden"


class NotFoundError(AppError):
    status_code = 404
    code = "NOT_FOUND"
    title = "Resource not found"


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"
    title = "Conflict"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "PAYLOAD_TOO_LARGE"
    title = "Payload too large"


class ValidationError(AppError):
    status_code = 422
    code = "VALIDATION_ERROR"
    title = "Validation error"

    @classmethod
    def single(cls, field: str | None, code: str, detail: str) -> ValidationError:
        return cls(detail, errors=[field_error(field, code, detail)])


class RateLimitedError(AppError):
    status_code = 429
    code = "RATE_LIMITED"
    title = "Too many requests"


_STATUS_META: dict[int, tuple[str, str]] = {
    400: ("BAD_REQUEST", "Bad request"),
    401: ("AUTHENTICATION_ERROR", "Authentication failed"),
    403: ("FORBIDDEN", "Forbidden"),
    404: ("NOT_FOUND", "Resource not found"),
    405: ("METHOD_NOT_ALLOWED", "Method not allowed"),
    409: ("CONFLICT", "Conflict"),
    413: ("PAYLOAD_TOO_LARGE", "Payload too large"),
    415: ("UNSUPPORTED_MEDIA_TYPE", "Unsupported media type"),
    422: ("VALIDATION_ERROR", "Validation error"),
    426: ("CLIENT_OUTDATED", "Client outdated"),
    429: ("RATE_LIMITED", "Too many requests"),
    500: ("INTERNAL_ERROR", "Internal server error"),
    503: ("SERVICE_UNAVAILABLE", "Service unavailable"),
}


def problem_body(
    status: int,
    code: str,
    title: str,
    detail: str,
    errors: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": ERROR_TYPE_BASE + code.lower(),
        "title": title,
        "status": status,
        "code": code,
        "detail": detail,
        "request_id": current_request_id(),
    }
    if errors:
        body["errors"] = errors
    if extra:
        body.update(extra)
    return body


def problem_response(
    status: int,
    code: str,
    title: str,
    detail: str,
    errors: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Response[dict[str, Any]]:
    resp_headers = {"X-Request-ID": current_request_id()}
    if headers:
        resp_headers.update(headers)
    return Response(
        content=problem_body(status, code, title, detail, errors, extra),
        status_code=status,
        media_type=MediaType.JSON,
        headers=resp_headers,
    )


def app_error_handler(_: Request, exc: AppError) -> Response[dict[str, Any]]:
    return problem_response(
        exc.status_code, exc.code, exc.title, exc.detail, exc.errors, exc.extra, exc.headers
    )


def validation_exception_handler(_: Request, exc: ValidationException) -> Response[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    if isinstance(exc.extra, list):
        for item in exc.extra:
            if isinstance(item, dict):
                errors.append(
                    field_error(item.get("key"), "INVALID_VALUE", str(item.get("message") or "Invalid value"))
                )
    return problem_response(422, "VALIDATION_ERROR", "Validation error", "Request validation failed", errors)


def http_exception_handler(_: Request, exc: HTTPException) -> Response[dict[str, Any]]:
    status = exc.status_code
    if isinstance(exc, NotAuthorizedException):
        status = 401
    elif isinstance(exc, PermissionDeniedException):
        status = 403
    elif isinstance(exc, NotFoundException):
        status = 404
    elif isinstance(exc, MethodNotAllowedException):
        status = 405
    elif isinstance(exc, TooManyRequestsException):
        status = 429
    code, title = _STATUS_META.get(status, ("HTTP_ERROR", "HTTP error"))
    detail = exc.detail if status < 500 else title
    if status == 404 and detail == "Not Found":
        detail = title
    return problem_response(status, code, title, detail, headers=exc.headers)


def integrity_error_handler(_: Request, exc: IntegrityError) -> Response[dict[str, Any]]:
    logger.info("integrity error: %s", exc.orig)
    return problem_response(409, "CONFLICT", "Conflict", "Resource conflicts with existing data")


def internal_error_handler(_: Request, exc: Exception) -> Response[dict[str, Any]]:
    logger.exception("unhandled error", exc_info=exc)
    return problem_response(500, "INTERNAL_ERROR", "Internal server error", "Internal server error")


EXCEPTION_HANDLERS: dict[Any, Any] = {
    AppError: app_error_handler,
    ValidationException: validation_exception_handler,
    HTTPException: http_exception_handler,
    IntegrityError: integrity_error_handler,
    Exception: internal_error_handler,
}
