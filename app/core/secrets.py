"""Encryption of customer secrets at rest (AI provider API keys, Google tokens): AES-256-GCM.

The key is managed separately from the rest of the configuration (`AI_SECRETS_KEY`, 32 bytes in base64)
so it can live in a secret manager and be rotated on its own. Every value is bound to its owner
(associated data), so a ciphertext copied to another company's row does not decrypt.
"""

import base64
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings
from app.core.errors import AppError

PREFIX = "v1:"


class SecretsNotConfiguredError(AppError):
    status_code = 503
    code = "SECRETS_NOT_CONFIGURED"
    title = "Secret storage is not configured"


# purpose -> (setting with the key, its env name, label of the local-only derived key)
_KEYS = {
    "ai": ("ai_secrets_key", "AI_SECRETS_KEY", b"edtech-ai-secrets:"),
    "google": ("google_tokens_key", "GOOGLE_TOKENS_KEY", b"edtech-google-tokens:"),
    "pii": ("ai_pii_key", "AI_PII_KEY", b"edtech-ai-pii:"),
}


def _key(purpose: str = "ai") -> bytes:
    """Each kind of secret has its own key, so leaking or rotating one does not touch the others."""
    settings = get_settings()
    attribute, env_name, label = _KEYS[purpose]
    configured: str = getattr(settings, attribute)
    if configured:
        try:
            key = base64.b64decode(configured, validate=True)
        except ValueError:
            key = b""
        if len(key) != 32:
            raise SecretsNotConfiguredError(f"{env_name} must be 32 bytes encoded in base64")
        return key
    if settings.environment == "production":
        raise SecretsNotConfiguredError(f"Set {env_name} to store these secrets")
    # local/test convenience only: derived key, never used in production
    return hashlib.sha256(label + settings.jwt_secret.encode()).digest()


def encrypt(plaintext: str, *, owner: str, purpose: str = "ai") -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_key(purpose)).encrypt(nonce, plaintext.encode(), owner.encode())
    return PREFIX + base64.b64encode(nonce + sealed).decode()


def decrypt(value: str, *, owner: str, purpose: str = "ai") -> str | None:
    """None when the value cannot be decrypted (rotated key, tampered or foreign ciphertext)."""
    if not value or not value.startswith(PREFIX):
        return None
    try:
        raw = base64.b64decode(value[len(PREFIX) :], validate=True)
        return AESGCM(_key(purpose)).decrypt(raw[:12], raw[12:], owner.encode()).decode()
    except ValueError, InvalidTag:
        return None


def fingerprint(data: bytes, *, purpose: str) -> str:
    """Keyed hash: equal inputs give equal ids, but an id cannot be brute-forced back without the key."""
    subkey = hashlib.sha256(b"fingerprint:" + _key(purpose)).digest()
    return hmac.new(subkey, data, hashlib.sha256).hexdigest()
