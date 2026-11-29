"""Password hashing (Argon2), JWT pairs, opaque tokens and Fernet helpers."""

import hashlib
import secrets
import uuid
from datetime import timedelta
from functools import lru_cache
from typing import Any

import anyio.to_thread
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
from litestar.exceptions import NotAuthorizedException
from litestar.security.jwt import Token

from app.config import get_settings
from app.db.base import utcnow

_hasher = PasswordHasher()


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return _hasher.hash(secrets.token_urlsafe(16))


def hash_password_sync(password: str) -> str:
    return _hasher.hash(password)


async def hash_password(password: str) -> str:
    return await anyio.to_thread.run_sync(_hasher.hash, password)


def _verify(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _dummy_hash(), password) and password_hash is not None
    except VerificationError, InvalidHashError:
        return False


async def verify_password(password_hash: str | None, password: str) -> bool:
    """Always runs a full Argon2 verification so timing does not leak user existence."""
    return await anyio.to_thread.run_sync(_verify, password_hash, password)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_opaque_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


# ------------------------------------------------------------------ JWT


def _encode(sub: str, ttl: timedelta, extras: dict[str, Any]) -> str:
    settings = get_settings()
    now = utcnow()
    token = Token(
        sub=sub,
        exp=now + ttl,
        iat=now,
        jti=uuid.uuid4().hex,
        extras=extras,
    )
    return token.encode(secret=settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_token_pair(
    *, user_id: uuid.UUID, organization_id: uuid.UUID, role_code: str, email: str
) -> dict[str, str]:
    settings = get_settings()
    access = _encode(
        str(organization_id),
        timedelta(minutes=settings.jwt_access_token_expire_minutes),
        {"user_id": str(user_id), "token_type": "access", "role_code": role_code, "email": email},
    )
    refresh = _encode(
        str(organization_id),
        timedelta(days=settings.jwt_refresh_token_expire_days),
        {"user_id": str(user_id), "token_type": "refresh"},
    )
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer"}


def decode_token(encoded: str, expected_type: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id) or raise NotAuthorizedException."""
    settings = get_settings()
    try:
        token = Token.decode(
            encoded_token=encoded, secret=settings.jwt_secret, algorithm=settings.jwt_algorithm
        )
        if token.extras.get("token_type") != expected_type:
            raise NotAuthorizedException("Invalid token type")
        return uuid.UUID(token.sub), uuid.UUID(str(token.extras["user_id"]))
    except NotAuthorizedException:
        raise
    except Exception as exc:  # malformed claims
        raise NotAuthorizedException("Invalid token") from exc


# ------------------------------------------------------------------ Fernet (secrets inside the email queue)


def _fernet() -> Fernet:
    return Fernet(get_settings().fernet_key)


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(value: str) -> str | None:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return None


# ------------------------------------------------------------------ SSE stream tickets

STREAM_TICKET_TTL = timedelta(minutes=15)


def create_stream_ticket(*, user_id: uuid.UUID, organization_id: uuid.UUID, run_id: uuid.UUID) -> str:
    """Short-lived token that only allows reading one run's event stream (EventSource cannot send headers)."""
    return _encode(
        str(organization_id),
        STREAM_TICKET_TTL,
        {"user_id": str(user_id), "token_type": "ai_stream", "run_id": str(run_id)},
    )


def decode_stream_ticket(encoded: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id, run_id) or raise NotAuthorizedException."""
    settings = get_settings()
    try:
        token = Token.decode(
            encoded_token=encoded, secret=settings.jwt_secret, algorithm=settings.jwt_algorithm
        )
        if token.extras.get("token_type") != "ai_stream":
            raise NotAuthorizedException("Invalid token type")
        return (
            uuid.UUID(token.sub),
            uuid.UUID(str(token.extras["user_id"])),
            uuid.UUID(str(token.extras["run_id"])),
        )
    except NotAuthorizedException:
        raise
    except Exception as exc:
        raise NotAuthorizedException("Invalid stream ticket") from exc
