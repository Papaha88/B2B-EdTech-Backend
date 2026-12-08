"""Password hashing (Argon2), JWT pairs, opaque tokens and Fernet helpers."""

import hashlib
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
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


LINKED_ACCOUNTS_CLAIM = "linked_user_ids"
MAX_LINKED_ACCOUNTS = 20


@dataclass(frozen=True, slots=True)
class TokenClaims:
    organization_id: uuid.UUID
    user_id: uuid.UUID
    linked_user_ids: tuple[uuid.UUID, ...]


def linked_user_ids(extras: dict[str, Any], user_id: uuid.UUID) -> tuple[uuid.UUID, ...]:
    """Accounts (same person, other organizations) proven with credentials at sign-in; always includes `user_id`."""
    raw = extras.get(LINKED_ACCOUNTS_CLAIM)
    ids: list[uuid.UUID] = [user_id]
    if isinstance(raw, list):
        for item in raw[:MAX_LINKED_ACCOUNTS]:
            try:
                parsed = uuid.UUID(str(item))
            except ValueError:
                continue
            if parsed not in ids:
                ids.append(parsed)
    return tuple(ids)


def create_token_pair(
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
    role_code: str,
    email: str,
    linked: Sequence[uuid.UUID] = (),
) -> dict[str, str]:
    settings = get_settings()
    linked_claim = [str(i) for i in dict.fromkeys([user_id, *linked])][:MAX_LINKED_ACCOUNTS]
    access = _encode(
        str(organization_id),
        timedelta(minutes=settings.jwt_access_token_expire_minutes),
        {
            "user_id": str(user_id),
            "token_type": "access",
            "role_code": role_code,
            "email": email,
            LINKED_ACCOUNTS_CLAIM: linked_claim,
        },
    )
    refresh = _encode(
        str(organization_id),
        timedelta(days=settings.jwt_refresh_token_expire_days),
        {"user_id": str(user_id), "token_type": "refresh", LINKED_ACCOUNTS_CLAIM: linked_claim},
    )
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer"}


def decode_token_claims(encoded: str, expected_type: str) -> TokenClaims:
    """Decode a signed token of `expected_type` or raise NotAuthorizedException."""
    settings = get_settings()
    try:
        token = Token.decode(
            encoded_token=encoded, secret=settings.jwt_secret, algorithm=settings.jwt_algorithm
        )
        if token.extras.get("token_type") != expected_type:
            raise NotAuthorizedException("Invalid token type")
        user_id = uuid.UUID(str(token.extras["user_id"]))
        return TokenClaims(
            organization_id=uuid.UUID(token.sub),
            user_id=user_id,
            linked_user_ids=linked_user_ids(token.extras, user_id),
        )
    except NotAuthorizedException:
        raise
    except Exception as exc:  # malformed claims
        raise NotAuthorizedException("Invalid token") from exc


def decode_token(encoded: str, expected_type: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id) or raise NotAuthorizedException."""
    claims = decode_token_claims(encoded, expected_type)
    return claims.organization_id, claims.user_id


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


def _decode_ticket(encoded: str, token_type: str, scope_claim: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id, scope id) of a scoped ticket or raise NotAuthorizedException."""
    settings = get_settings()
    try:
        token = Token.decode(
            encoded_token=encoded, secret=settings.jwt_secret, algorithm=settings.jwt_algorithm
        )
        if token.extras.get("token_type") != token_type:
            raise NotAuthorizedException("Invalid token type")
        return (
            uuid.UUID(token.sub),
            uuid.UUID(str(token.extras["user_id"])),
            uuid.UUID(str(token.extras[scope_claim])),
        )
    except NotAuthorizedException:
        raise
    except Exception as exc:
        raise NotAuthorizedException("Invalid ticket") from exc


def decode_stream_ticket(encoded: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id, run_id) or raise NotAuthorizedException."""
    return _decode_ticket(encoded, "ai_stream", "run_id")


# ------------------------------------------------------------------ video playback tickets


def create_video_ticket(
    *, user_id: uuid.UUID, organization_id: uuid.UUID, asset_id: uuid.UUID, ttl: timedelta
) -> str:
    """Token that only allows streaming one video asset (a <video> element cannot send headers)."""
    return _encode(
        str(organization_id),
        ttl,
        {"user_id": str(user_id), "token_type": "video_playback", "asset_id": str(asset_id)},
    )


def decode_video_ticket(encoded: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Return (organization_id, user_id, asset_id) or raise NotAuthorizedException."""
    return _decode_ticket(encoded, "video_playback", "asset_id")
