"""Litestar exception handlers producing the unified error format."""

from __future__ import annotations

import uuid
from typing import Any

from litestar import Request
from litestar.exceptions import (
    HTTPException as LitestarHTTPException,
    ValidationException as LitestarValidationException,
)
from litestar.response import Response

from app.api.errors import AppError


def _error_body(
    *,
    status: int,
    code: str,
    title: str,
    detail: str,
    errors: list[dict[str, str]] | None = None,
    request_id: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": f"https://api.edtech.local/errors/{code.lower()}",
        "title": title,
        "status": status,
        "code": code,
        "detail": detail,
        "request_id": request_id,
    }
    if errors:
        body["errors"] = errors
    return body


def app_error_handler(request: Request, exc: AppError) -> Response:
    request_id = str(request.scope.get("request_id") or uuid.uuid4())
    return Response(
        content=_error_body(
            status=exc.status_code,
            code=exc.code,
            title=exc.title,
            detail=exc.detail,
            errors=exc.errors,
            request_id=request_id,
        ),
        status_code=exc.status_code,
    )


def http_error_handler(request: Request, exc: LitestarHTTPException) -> Response:
    request_id = str(request.scope.get("request_id") or uuid.uuid4())
    detail = exc.detail if isinstance(exc.detail, str) else "Request failed"
    if isinstance(exc, LitestarValidationException):
        code, title = "VALIDATION_ERROR", "Validation error"
    elif exc.status_code == 401:
        code, title = "AUTHENTICATION_ERROR", "Authentication failed"
    elif exc.status_code == 403:
        code, title = "FORBIDDEN", "Access denied"
    elif exc.status_code == 404:
        code, title = "NOT_FOUND", "Resource not found"
    else:
        code, title = f"HTTP_{exc.status_code}", "Request failed"
    return Response(
        content=_error_body(
            status=exc.status_code, code=code, title=title, detail=detail, request_id=request_id
        ),
        status_code=exc.status_code,
    )


def internal_error_handler(request: Request, exc: Exception) -> Response:
    request_id = str(request.scope.get("request_id") or uuid.uuid4())
    return Response(
        content=_error_body(
            status=500,
            code="INTERNAL_ERROR",
            title="Internal server error",
            detail="An unexpected error occurred",
            request_id=request_id,
        ),
        status_code=500,
    )
