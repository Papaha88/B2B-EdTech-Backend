"""Public authentication endpoints (rate limited)."""

import uuid
from typing import Annotated

import msgspec
from litestar import Controller, Request, get, post
from litestar.datastructures import State
from litestar.middleware.rate_limit import RateLimitConfig
from litestar.security.jwt import Token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.errors import AuthenticationError, NotFoundError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.schemas import Email, Name128, Password, Schema
from app.core.security import (
    create_token_pair,
    decode_token_claims,
    hash_password,
    hash_token,
    linked_user_ids,
)
from app.db.base import UserStatus, utcnow
from app.db.models import OnboardingToken, Organization, User
from app.domains.auth.service import (
    SignIn,
    linked_accounts,
    linked_after_password_set,
    load_active_user,
    sign_in,
    switch_organization,
)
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
    organization_slug: Annotated[str, msgspec.Meta(min_length=1, max_length=64)] | None = None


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


class OrganizationAccount(Schema, kw_only=True):
    id: uuid.UUID
    name: str
    slug: str
    current: bool


class SwitchOrganizationRequest(Schema, kw_only=True):
    organization_id: uuid.UUID


INVALID_ACTIVATION = "Activation token is invalid or expired"


def _pair(user: User, linked: tuple[uuid.UUID, ...] = ()) -> TokenPair:
    return TokenPair(
        **create_token_pair(
            user_id=user.id,
            organization_id=user.organization_id,
            role_code=user.role_code,
            email=user.email,
            linked=linked,
        )
    )


def _signed_in(result: SignIn) -> TokenPair:
    return _pair(result.user, result.linked)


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
            pair = _signed_in(await linked_after_password_set(db_session, admin, data.admin_password))
            return RegisterResponse(
                organization=OrganizationBrief(id=org.id, name=org.name, slug=org.slug),
                access_token=pair.access_token,
                refresh_token=pair.refresh_token,
            )

        @post(
            "/login",
            status_code=200,
            summary="Sign in with email and password",
            description=(
                "Signs in to the most recently used organization among the accounts whose password matches; "
                "`organization_slug` (legacy) pins the organization."
            ),
        )
        async def login(self, db_session: AsyncSession, data: LoginRequest) -> TokenPair:
            return _signed_in(await sign_in(db_session, data.email, data.password, data.organization_slug))

        @post("/activate", status_code=200)
        async def activate(self, db_session: AsyncSession, data: ActivateRequest) -> TokenPair:
            token, user = await _valid_onboarding(db_session, data.token, lock=True)
            token.used_at = utcnow()
            user.status = UserStatus.active
            user.password_hash = await hash_password(data.password)
            await db_session.flush()
            result = await linked_after_password_set(db_session, user, data.password)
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
            return _signed_in(result)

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
                claims = decode_token_claims(data.refresh_token, "refresh")
            except Exception as exc:
                raise AuthenticationError("Invalid refresh token") from exc
            user = await load_active_user(db_session, claims.organization_id, claims.user_id)
            if user is None:
                raise AuthenticationError("Invalid refresh token")
            return _pair(user, claims.linked_user_ids)

    return AuthController


class SessionController(Controller):
    path = "/auth/session"
    tags = ["Auth"]

    @get(
        "/organizations",
        summary="Organizations of the signed-in person",
        description="Organizations whose accounts were verified with the same credentials at sign-in.",
    )
    async def organizations(
        self, db_session: AsyncSession, current_user: CurrentUser, request: Request[CurrentUser, Token, State]
    ) -> list[OrganizationAccount]:
        linked = linked_user_ids(request.auth.extras, current_user.id)
        return [
            OrganizationAccount(
                id=a.organization.id,
                name=a.organization.name,
                slug=a.organization.slug,
                current=a.user.id == current_user.id,
            )
            for a in await linked_accounts(db_session, current_user.email, linked)
        ]

    @post(
        "/switch",
        status_code=200,
        summary="Switch to another organization",
        description="Issues tokens for the caller's verified account in another organization.",
    )
    async def switch(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        request: Request[CurrentUser, Token, State],
        data: SwitchOrganizationRequest,
    ) -> TokenPair:
        linked = linked_user_ids(request.auth.extras, current_user.id)
        user = await switch_organization(db_session, current_user.email, linked, data.organization_id)
        return _pair(user, linked)
