"""JWT authentication for Litestar."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


from litestar.connection import ASGIConnection
from litestar.security.jwt import JWTAuth, Token

from app.api.errors import AuthenticationError
from app.infrastructure.config import get_settings


@dataclass(frozen=True)
class AuthContext:
    """Authenticated principal resolved from JWT + DB checks."""

    user_id: uuid.UUID
    organization_id: uuid.UUID
    role_code: str
    email: str


class AccessToken(Token):
    """JWT token payload: identifies user only; tenant context is re-checked in DB."""


class RefreshToken(Token):
    """Refresh token; user_id and token_type live in extras."""


def _retrieve_user_handler(token: AccessToken, connection: ASGIConnection) -> AuthContext:
    if token.extras.get("token_type") != "access":
        raise AuthenticationError("Invalid token type")
    return AuthContext(
        user_id=uuid.UUID(token.extras["user_id"]),
        organization_id=uuid.UUID(token.sub),
        role_code=token.extras.get("role_code", "employee"),
        email=token.extras.get("email", ""),
    )


jwt_auth = JWTAuth[AuthContext](
    retrieve_user_handler=_retrieve_user_handler,
    token_secret=get_settings().jwt_secret_str,
    algorithm=get_settings().jwt_algorithm,
    default_token_expiration=timedelta(minutes=get_settings().jwt_access_token_expire_minutes),
    exclude=[
        "/api/v1/auth/register",
        "/api/v1/auth/login",
        "/api/v1/auth/activate",
        "/api/v1/auth/refresh",
        "/api/v1/plans",
        "/api/v1/health",
        "/api/v1/version",
        # OpenAPI docs (schema/swagger/redoc/elements) contain no business
        # data and must be reachable without a token.
        "/api/v1/schema",
    ],
)


def create_access_token(
    *, user_id: uuid.UUID, organization_id: uuid.UUID, role_code: str, email: str
) -> str:
    token = AccessToken(
        sub=str(organization_id),
        exp=datetime.now(timezone.utc)
        + timedelta(minutes=get_settings().jwt_access_token_expire_minutes),
        extras={
            "user_id": str(user_id),
            "token_type": "access",
            "role_code": role_code,
            "email": email,
        },
    )
    return token.encode(secret=get_settings().jwt_secret_str, algorithm=get_settings().jwt_algorithm)


def create_refresh_token(*, user_id: uuid.UUID, organization_id: uuid.UUID) -> str:
    token = RefreshToken(
        sub=str(organization_id),
        exp=datetime.now(timezone.utc)
        + timedelta(days=get_settings().jwt_refresh_token_expire_days),
        extras={"user_id": str(user_id), "token_type": "refresh"},
    )
    return token.encode(secret=get_settings().jwt_secret_str, algorithm=get_settings().jwt_algorithm)


def decode_refresh_token(raw: str) -> RefreshToken:
    try:
        token = RefreshToken.decode(
            raw, secret=get_settings().jwt_secret_str, algorithm=get_settings().jwt_algorithm
        )
    except Exception as exc:  # noqa: BLE001 - any decode failure is an auth error
        raise AuthenticationError("Invalid refresh token") from exc
    if token.extras.get("token_type") != "refresh":
        raise AuthenticationError("Invalid token type")
    return token
