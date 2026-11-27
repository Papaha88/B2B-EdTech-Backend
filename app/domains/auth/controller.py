"""Public authentication endpoints (rate limited)."""

import uuid
from typing import Annotated

import msgspec
from litestar import Controller, post
from litestar.middleware.rate_limit import RateLimitConfig
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.errors import AuthenticationError, NotFoundError
from app.core.events import emit_event
from app.core.schemas import Email, Name128, Password, Schema
from app.core.security import create_token_pair, decode_token, hash_password, hash_token, verify_password
from app.db.base import OrganizationStatus, UserStatus, utcnow
from app.db.models import OnboardingToken, Organization, User
from app.domains.auth.service import load_active_user
from app.domains.organizations.service import register_organization


class RegisterRequest(Schema, kw_only=True):
    organization_name: Annotated[str, msgspec.Meta(min_length=2, max_length=255)]
    admin_email: Email
    admin_password: Password
    admin_first_name: Name128
    admin_last_name: Name128


class OrganizationBrief(Schema, kw_only=True):
    id: uuid.UUID
    name: str
    slug: str


class RegisterResponse(Schema, kw_only=True):
    organization: OrganizationBrief
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class LoginRequest(Schema, kw_only=True):
    email: Annotated[str, msgspec.Meta(min_length=1, max_length=320)]
    password: Annotated[str, msgspec.Meta(min_length=1, max_length=128)]
    organization_slug: Annotated[str, msgspec.Meta(min_length=1, max_length=64)]


class TokenPair(Schema, kw_only=True):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class ActivateRequest(Schema, kw_only=True):
    token: Annotated[str, msgspec.Meta(min_length=1, max_length=256)]
    password: Password


class TokenRequest(Schema, kw_only=True):
    token: Annotated[str, msgspec.Meta(min_length=1, max_length=256)]


class OrganizationSlugResponse(Schema, kw_only=True):
    organization_slug: str


class RefreshRequest(Schema, kw_only=True):
    refresh_token: Annotated[str, msgspec.Meta(min_length=1, max_length=4096)]


INVALID_ACTIVATION = "Activation token is invalid or expired"


def _pair(user: User) -> TokenPair:
    return TokenPair(
        **create_token_pair(
            user_id=user.id, organization_id=user.organization_id, role_code=user.role_code, email=user.email
        )
    )


async def _valid_onboarding(session: AsyncSession, raw: str, *, lock: bool) -> tuple[OnboardingToken, User]:
    stmt = (
        select(OnboardingToken, User)
        .join(User, User.id == OnboardingToken.user_id)
        .where(OnboardingToken.token_hash == hash_token(raw))
    )
    if lock:
        stmt = stmt.with_for_update(of=OnboardingToken)
    row = (await session.execute(stmt)).first()
    if row is None:
        raise NotFoundError(INVALID_ACTIVATION)
    token, user = row
    if token.used_at is not None or token.expires_at <= utcnow() or user.status == UserStatus.blocked:
        raise NotFoundError(INVALID_ACTIVATION)
    return token, user


def build_auth_controller(rate_limit: RateLimitConfig) -> type[Controller]:
    class AuthController(Controller):
        path = "/auth"
        tags = ["Auth"]
        middleware = [rate_limit.middleware]

        @post("/register", status_code=201)
        async def register(self, db_session: AsyncSession, data: RegisterRequest) -> RegisterResponse:
            org, admin = await register_organization(
                db_session,
                organization_name=data.organization_name,
                admin_email=data.admin_email,
                admin_password=data.admin_password,
                admin_first_name=data.admin_first_name,
                admin_last_name=data.admin_last_name,
            )
            pair = _pair(admin)
            return RegisterResponse(
                organization=OrganizationBrief(id=org.id, name=org.name, slug=org.slug),
                access_token=pair.access_token,
                refresh_token=pair.refresh_token,
            )

        @post("/login", status_code=200)
        async def login(self, db_session: AsyncSession, data: LoginRequest) -> TokenPair:
            row = (
                await db_session.execute(
                    select(User, Organization.status)
                    .join(Organization, Organization.id == User.organization_id)
                    .where(Organization.slug == data.organization_slug.strip().lower())
                    .where(User.email == data.email.strip().lower())
                )
            ).first()
            user, org_status = row if row else (None, None)
            password_ok = await verify_password(user.password_hash if user else None, data.password)
            if user is None or org_status != OrganizationStatus.active or not password_ok:
                raise AuthenticationError("Invalid credentials")
            if user.status != UserStatus.active:
                raise AuthenticationError("Account is not active")
            return _pair(user)

        @post("/activate", status_code=200)
        async def activate(self, db_session: AsyncSession, data: ActivateRequest) -> TokenPair:
            token, user = await _valid_onboarding(db_session, data.token, lock=True)
            token.used_at = utcnow()
            user.status = UserStatus.active
            user.password_hash = await hash_password(data.password)
            await db_session.flush()
            record_action(
                db_session,
                organization_id=user.organization_id,
                actor_id=user.id,
                action="user.activated",
                target_type="user",
                target_id=user.id,
                changes={"status": "active"},
                department_id=user.department_id,
            )
            emit_event(
                db_session,
                "user.activated",
                aggregate_type="user",
                aggregate_id=user.id,
                actor_id=user.id,
                organization_id=user.organization_id,
                department_id=user.department_id,
                payload={"employee_id": user.id},
            )
            return _pair(user)

        @post("/organization", status_code=200)
        async def organization_for_token(
            self, db_session: AsyncSession, data: TokenRequest
        ) -> OrganizationSlugResponse:
            _, user = await _valid_onboarding(db_session, data.token, lock=False)
            if user.status != UserStatus.pending:
                raise NotFoundError(INVALID_ACTIVATION)
            slug = await db_session.scalar(
                select(Organization.slug).where(Organization.id == user.organization_id)
            )
            return OrganizationSlugResponse(organization_slug=slug or "")

        @post("/refresh", status_code=200)
        async def refresh(self, db_session: AsyncSession, data: RefreshRequest) -> TokenPair:
            try:
                organization_id, user_id = decode_token(data.refresh_token, "refresh")
            except Exception as exc:
                raise AuthenticationError("Invalid refresh token") from exc
            user = await load_active_user(db_session, organization_id, user_id)
            if user is None:
                raise AuthenticationError("Invalid refresh token")
            return _pair(user)

    return AuthController
