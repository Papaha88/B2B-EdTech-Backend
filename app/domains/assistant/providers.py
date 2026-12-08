"""AI provider of a company: the platform's standard model or the company's own gateway (BYOK).

- The standard provider is limited by tariff quotas; its model name and keys never leave the server.
- A custom OpenAI-compatible endpoint is available to admins on tariffs that allow it. Requests are
  proxied by the platform; the API key is stored encrypted and is never returned or logged.
- A failing custom endpoint is never silently replaced by the standard provider: company data does not
  go where the admin did not send it.
- The custom URL is validated against SSRF when saved and again before every call.
"""

import asyncio
import ipaddress
import logging
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core import secrets
from app.core.errors import AppError, ForbiddenError, ValidationError, field_error
from app.core.permissions import CurrentUser
from app.db.base import utcnow
from app.db.models import AIProviderSettings, Plan, Subscription
from app.domains.ai.catalog import ModelSpec, get_catalog
from app.domains.ai.llm import LLMClient, LLMError, OpenAICompatibleClient
from app.domains.ai.pii.guard import pii_exempt
from app.domains.assistant.quota import Limit

logger = logging.getLogger("app.assistant.providers")

BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp")
CONNECT_FAILED = "Не удалось подключиться: проверьте ключ и URL"


class CustomEndpointError(AppError):
    status_code = 400
    code = "CUSTOM_ENDPOINT_ERROR"
    title = "Custom AI endpoint error"


def auth_error() -> CustomEndpointError:
    return CustomEndpointError(
        CONNECT_FAILED,
        code="CUSTOM_ENDPOINT_AUTH_ERROR",
        extra={"retryable": False, "provider_type": "custom"},
    )


def unreachable_error() -> CustomEndpointError:
    return CustomEndpointError(
        CONNECT_FAILED,
        code="CUSTOM_ENDPOINT_UNREACHABLE",
        extra={"retryable": True, "provider_type": "custom"},
    )


# ------------------------------------------------------------------ tariff


@dataclass(frozen=True, slots=True)
class PlanAI:
    code: str
    limit: Limit
    custom_allowed: bool


FREE_FALLBACK = PlanAI("free", Limit(per_day=None, per_employee=False), custom_allowed=False)


async def plan_ai(session: AsyncSession, organization_id: uuid.UUID) -> PlanAI:
    plan = await session.scalar(
        select(Plan)
        .join(Subscription, Subscription.plan_code == Plan.code)
        .where(Subscription.organization_id == organization_id)
    )
    if plan is None:
        return FREE_FALLBACK
    return PlanAI(
        code=plan.code,
        limit=Limit(per_day=plan.ai_requests_per_day, per_employee=plan.ai_quota_per_employee),
        custom_allowed=plan.ai_custom_provider,
    )


# ------------------------------------------------------------------ SSRF protection


def _unsafe(detail: str) -> ValidationError:
    return ValidationError(detail, errors=[field_error("base_url", "UNSAFE_URL", detail)])


def is_public_address(raw: str) -> bool:
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    # is_global is false for private, loopback, link-local (incl. cloud metadata 169.254.169.254),
    # CGNAT, unique-local, documentation and other reserved ranges
    return address.is_global and not address.is_multicast


async def _resolve_host(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list({info[4][0] for info in infos})


async def validate_base_url(raw: str) -> str:
    """Normalize the URL of a custom gateway and make sure it cannot reach internal services."""
    settings = get_settings()
    url = (raw or "").strip()
    if not url or len(url) > 500:
        raise _unsafe("Укажите адрес API (до 500 символов)")
    parts = urlsplit(url)
    allowed_schemes = {"https", "http"} if settings.ai_custom_provider_allow_insecure else {"https"}
    if parts.scheme not in allowed_schemes:
        raise _unsafe("Адрес должен начинаться с https://")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise _unsafe("Адрес не должен содержать логин, параметры или якорь")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise _unsafe("В адресе нет имени хоста")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise _unsafe("Некорректный порт") from None

    if not settings.ai_custom_provider_allow_insecure:
        if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES) or "." not in host and ":" not in host:
            raise _unsafe("Этот адрес недоступен для подключения")
        try:
            ipaddress.ip_address(host)
            addresses = [host]
        except ValueError:
            try:
                addresses = await _resolve_host(host, port)
            except OSError:
                raise _unsafe("Не удалось определить адрес хоста") from None
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise _unsafe("Адрес указывает на внутреннюю сеть и недоступен для подключения")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


# ------------------------------------------------------------------ clients


def _default_custom_client(base_url: str, api_key: str) -> LLMClient:
    # no redirects (a redirect could lead to an internal address), no automatic retries
    return OpenAICompatibleClient(
        get_settings(), base_url=base_url, api_key=api_key, follow_redirects=False, max_retries=0
    )


custom_client_factory: Callable[[str, str], LLMClient] = _default_custom_client


def custom_model(model_name: str) -> ModelSpec:
    return ModelSpec(id=model_name, name="custom", stream=False)


async def check_connection(base_url: str, api_key: str, model_name: str) -> int:
    """One tiny request to the custom gateway. Returns latency in ms or raises a CustomEndpointError."""
    client = custom_client_factory(base_url, api_key)
    started = time.monotonic()
    try:
        with pii_exempt():
            await asyncio.wait_for(
                client.complete(
                    model=custom_model(model_name), messages=[{"role": "user", "content": "ping"}], tools=[]
                ),
                timeout=get_settings().ai_assistant_timeout_seconds,
            )
    except LLMError as exc:
        # only the status goes to the log: the provider's message may echo the key
        logger.info("custom AI endpoint check failed: status=%s", exc.status_code)
        raise (auth_error() if exc.status_code in (401, 403) else unreachable_error()) from None
    except TimeoutError, OSError:
        raise unreachable_error() from None
    return int((time.monotonic() - started) * 1000)


# ------------------------------------------------------------------ settings


async def get_row(session: AsyncSession, organization_id: uuid.UUID) -> AIProviderSettings | None:
    return await session.scalar(
        select(AIProviderSettings).where(AIProviderSettings.organization_id == organization_id)
    )


def _api_key(row: AIProviderSettings) -> str | None:
    return secrets.decrypt(row.api_key_encrypted or "", owner=str(row.organization_id))


def require_custom_plan(plan: PlanAI) -> None:
    if not plan.custom_allowed:
        raise ForbiddenError(
            "Свой провайдер ИИ доступен на тарифах Бизнес и Корпоративный",
            code="PLAN_UPGRADE_REQUIRED",
            extra={"plan_code": plan.code},
        )


def is_custom_active(row: AIProviderSettings | None, plan: PlanAI) -> bool:
    """Custom is used only when enabled, complete and allowed by the *current* tariff (a downgrade
    switches the company back to the standard provider and its quotas without deleting the settings)."""
    return bool(
        row is not None
        and plan.custom_allowed
        and row.is_custom_enabled
        and row.base_url
        and row.model_name
        and row.api_key_encrypted
    )


async def uses_custom_provider(session: AsyncSession, organization_id: uuid.UUID) -> bool:
    row = await get_row(session, organization_id)
    return row is not None and is_custom_active(row, await plan_ai(session, organization_id))


async def save(
    session: AsyncSession,
    user: CurrentUser,
    *,
    base_url: str,
    api_key: str | None,
    model_name: str,
    is_custom_enabled: bool,
) -> AIProviderSettings:
    plan = await plan_ai(session, user.organization_id)
    require_custom_plan(plan)  # checked on the server on every save, whatever the UI shows
    row = await get_row(session, user.organization_id)
    url = await validate_base_url(base_url)
    model_name = model_name.strip()
    key = (api_key or "").strip() or (_api_key(row) if row else None)
    if not key:
        raise ValidationError.single("api_key", "REQUIRED_FIELD_MISSING", "Укажите API-ключ")
    if is_custom_enabled:
        await check_connection(url, key, model_name)  # an invalid key is rejected, nothing is saved
    if row is None:
        row = AIProviderSettings(id=uuid.uuid4(), organization_id=user.organization_id)
        session.add(row)
    row.base_url = url
    row.model_name = model_name
    row.api_key_encrypted = secrets.encrypt(key, owner=str(user.organization_id))
    row.api_key_hint = "…" + key[-4:] if len(key) >= 8 else "…"
    row.is_custom_enabled = is_custom_enabled
    row.verified_at = utcnow() if is_custom_enabled else row.verified_at
    row.updated_by = user.id
    row.updated_at = utcnow()
    await session.flush()
    return row


async def test_saved_or_given(
    session: AsyncSession,
    user: CurrentUser,
    *,
    base_url: str | None,
    api_key: str | None,
    model_name: str | None,
) -> int:
    plan = await plan_ai(session, user.organization_id)
    require_custom_plan(plan)
    row = await get_row(session, user.organization_id)
    url = await validate_base_url(base_url or (row.base_url if row else "") or "")
    key = (api_key or "").strip() or (_api_key(row) if row else None)
    model = (model_name or "").strip() or (row.model_name if row else None)
    if not key or not model:
        raise ValidationError.single("api_key", "REQUIRED_FIELD_MISSING", "Укажите API-ключ и модель")
    return await check_connection(url, key, model)


# ------------------------------------------------------------------ choosing the provider for a request


@dataclass(slots=True)
class Resolved:
    provider_type: str  # default | custom
    llm: LLMClient
    model: ModelSpec
    plan: PlanAI

    @property
    def limit(self) -> Limit:
        return self.plan.limit


async def resolve(session: AsyncSession, user: CurrentUser, default_llm: LLMClient) -> Resolved:
    plan = await plan_ai(session, user.organization_id)
    row = await get_row(session, user.organization_id)
    if is_custom_active(row, plan):
        assert row is not None
        key = _api_key(row)
        if key is None:
            raise auth_error()  # the stored key cannot be decrypted (rotated secret): re-enter it
        try:
            url = await validate_base_url(row.base_url or "")  # re-checked before every call
        except ValidationError:
            raise unreachable_error() from None
        return Resolved("custom", custom_client_factory(url, key), custom_model(row.model_name or ""), plan)
    return Resolved("default", default_llm, get_catalog().get(None), plan)


def view(row: AIProviderSettings | None, plan: PlanAI) -> dict[str, Any]:
    return {
        "plan_code": plan.code,
        "custom_allowed": plan.custom_allowed,
        "provider_type": "custom" if is_custom_active(row, plan) else "default",
        "is_custom_enabled": bool(row and row.is_custom_enabled),
        "base_url": row.base_url if row else None,
        "model_name": row.model_name if row else None,
        "has_api_key": bool(row and row.api_key_encrypted),
        "api_key_hint": row.api_key_hint if row else None,
        "verified_at": row.verified_at if row else None,
        "updated_at": row.updated_at if row else None,
    }
