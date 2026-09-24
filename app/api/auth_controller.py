"""Auth endpoints: register, login, activate, refresh."""

from __future__ import annotations

import secrets
import uuid
from typing import Annotated

from litestar import post
from litestar.di import Provide
from litestar.params import Body
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    ActivateRequest,
    LoginRequest,
    OnboardingOrganizationRequest,
    OnboardingOrganizationResponse,
    OrganizationResponse,
    RefreshRequest,
    RegisterRequest,
    TokenPairResponse,
)
from app.api.errors import AuthenticationError
from app.auth.jwt_auth import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
)
from app.auth.security import hash_password, verify_password
from app.infrastructure.db.engine import get_db_session
from app.organizations.models import Organization
from app.organizations.service import ensure_default_plans, register_organization
from app.users.models import User
from app.users.service import activate_employee, get_onboarding_organization_slug

# A real argon2 hash of a random throwaway password, computed once at import,
# used to equalize login response timing when the user or slug does not exist
DUMMY_ARGON2_HASH = hash_password(secrets.token_urlsafe(32))


async def _issue_tokens(user: User) -> TokenPairResponse:
    return TokenPairResponse(
        access_token=create_access_token(
            user_id=user.id,
            organization_id=user.organization_id,
            role_code=user.role_code,
            email=user.email,
        ),
        refresh_token=create_refresh_token(
            user_id=user.id, organization_id=user.organization_id
        ),
    )


@post("/auth/register", dependencies={"session": Provide(get_db_session)})
async def register(
    data: Annotated[RegisterRequest, Body()],
    session: AsyncSession,
) -> dict:
    await ensure_default_plans(session)
    organization, admin = await register_organization(
        session,
        organization_name=data.organization_name,
        admin_email=str(data.admin_email),
        admin_password=data.admin_password,
        admin_first_name=data.admin_first_name,
        admin_last_name=data.admin_last_name,
    )
    tokens = await _issue_tokens(admin)
    return {
        "organization": OrganizationResponse(
            id=organization.id, name=organization.name, slug=organization.slug
        ).model_dump(mode="json"),
        **tokens.model_dump(),
    }


@post("/auth/login", dependencies={"session": Provide(get_db_session)})
async def login(data: Annotated[LoginRequest, Body()], session: AsyncSession) -> TokenPairResponse:
    # Canonical login: email + organization slug + password
    org_result = await session.execute(
        select(Organization).where(Organization.slug == data.organization_slug)
    )
    organization = org_result.scalar_one_or_none()
    user: User | None = None
    if organization is not None:
        user_result = await session.execute(
            select(User).where(
                User.organization_id == organization.id, User.email == str(data.email)
            )
        )
        user = user_result.scalar_one_or_none()

    # Uniform failure path: always run a password verification so response
    # timing does not reveal whether the slug or email exists
    password_ok = False
    if user is not None and user.password_hash is not None:
        password_ok = verify_password(data.password, user.password_hash)
    else:
        verify_password(data.password, DUMMY_ARGON2_HASH)

    if (
        organization is None
        or organization.status != "active"
        or user is None
        or not password_ok
    ):
        raise AuthenticationError("Invalid credentials")
    if user.status != "active":
        raise AuthenticationError("Account is not active")
    return await _issue_tokens(user)


@post("/auth/activate", dependencies={"session": Provide(get_db_session)})
async def activate(
    data: Annotated[ActivateRequest, Body()], session: AsyncSession
) -> TokenPairResponse:
    user = await activate_employee(session, raw_token=data.token, password=data.password)
    return await _issue_tokens(user)


@post("/auth/organization", dependencies={"session": Provide(get_db_session)})
async def onboarding_organization(
    data: Annotated[OnboardingOrganizationRequest, Body()], session: AsyncSession
) -> OnboardingOrganizationResponse:
    organization_slug = await get_onboarding_organization_slug(
        session, raw_token=data.token
    )
    return OnboardingOrganizationResponse(organization_slug=organization_slug)


@post("/auth/refresh", dependencies={"session": Provide(get_db_session)})
async def refresh(
    data: Annotated[RefreshRequest, Body()], session: AsyncSession
) -> TokenPairResponse:
    token = decode_refresh_token(data.refresh_token)
    user = await session.get(User, uuid.UUID(token.extras["user_id"]))
    if (
        user is None
        or user.status != "active"
        or user.organization_id != uuid.UUID(token.sub)
    ):
        raise AuthenticationError("Invalid refresh token")
    return await _issue_tokens(user)
