"""Public authentication endpoints (rate limited)."""

import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta
from typing import Annotated

import msgspec
from litestar import Controller, Request, get, post
from litestar.datastructures import State
from litestar.middleware.rate_limit import RateLimitConfig
from litestar.security.jwt import Token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import AuthenticationError, ConflictError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.core.schemas import Email, Name128, Password, Schema
from app.core.security import (
    create_token_pair,
    decode_token_claims,
    hash_password,
    hash_token,
    linked_user_ids,
    new_opaque_token,
    verify_password,
)
from app.db.base import EmailStatus, OrganizationStatus, UserStatus, utcnow
from app.db.models import EmailTask, EmailVerificationChallenge, OnboardingToken, Organization, User
from app.domains.auth.service import (
    SignIn,
    linked_accounts,
    load_active_user,
    sign_in,
    sign_in_user,
    switch_organization,
)
from app.domains.notifications.email import enqueue_email
from app.domains.organizations.service import register_organization

SKIP_RATE_LIMIT_OPT = "skip_rate_limit"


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
    email: Email
    verification_required: bool = True
    registration_key: str


class RegistrationKeyRequest(Schema, kw_only=True):
    registration_key: Annotated[str, msgspec.Meta(min_length=1, max_length=128)]


class RegistrationResumeResponse(Schema, kw_only=True):
    email: Email
    verification_required: bool = True


class ResendVerificationRequest(Schema, kw_only=True):
    email: Email


class ResendVerificationResponse(Schema, kw_only=True):
    accepted: bool = True


class VerifyEmailRequest(Schema, kw_only=True):
    email: Email
    code: Annotated[str, msgspec.Meta(pattern=r"^\d{6}$")]


class VerifyEmailResponse(Schema, kw_only=True):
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
            email = data.admin_email.strip().lower()
            existing = await db_session.scalar(
                select(User).where(User.email == email, User.role_code == "admin").limit(1)
            )
            raw_registration_key, key_hash = new_opaque_token()
            if existing is not None:
                if existing.status != UserStatus.pending:
                    raise ConflictError(
                        "An administrator with this email already exists",
                        errors=[field_error("admin_email", "EMAIL_TAKEN")],
                    )
                if not await verify_password(existing.password_hash, data.admin_password):
                    raise ConflictError(
                        "An administrator with this email already exists",
                        errors=[field_error("admin_email", "EMAIL_TAKEN")],
                    )
                for stale_key in await db_session.scalars(
                    select(OnboardingToken).where(
                        OnboardingToken.user_id == existing.id,
                        OnboardingToken.used_at.is_(None),
                    )
                ):
                    stale_key.used_at = utcnow()
                db_session.add(
                    OnboardingToken(
                        user_id=existing.id,
                        token_hash=key_hash,
                        expires_at=utcnow() + timedelta(days=1),
                    )
                )
                org = await db_session.get(Organization, existing.organization_id)
                if org is None:
                    raise NotFoundError("Organization not found")
                admin = existing
            else:
                org, admin = await register_organization(
                    db_session,
                    organization_name=data.organization_name,
                    admin_email=email,
                    admin_password=data.admin_password,
                    admin_first_name=data.admin_first_name,
                    admin_last_name=data.admin_last_name,
                    admin_status=UserStatus.pending,
                )
                raw_registration_key, key_hash = new_opaque_token()
                db_session.add(
                    OnboardingToken(
                        user_id=admin.id,
                        token_hash=key_hash,
                        expires_at=utcnow() + timedelta(days=1),
                    )
                )
            raw_code = f"{secrets.randbelow(1_000_000):06d}"
            challenge = EmailVerificationChallenge(
                user_id=admin.id,
                code_hash=hashlib.sha256(raw_code.encode()).hexdigest(),
                expires_at=utcnow() + timedelta(minutes=get_settings().email_verification_code_ttl_minutes),
            )
            stale_challenges = list(
                await db_session.scalars(
                    select(EmailVerificationChallenge).where(
                        EmailVerificationChallenge.user_id == admin.id,
                        EmailVerificationChallenge.used_at.is_(None),
                    )
                )
            )
            for stale in stale_challenges:
                stale.used_at = utcnow()
            db_session.add(challenge)
            await enqueue_email(
                db_session,
                recipient=admin.email,
                template="email_verification",
                values={"ttl_minutes": get_settings().email_verification_code_ttl_minutes},
                secret_values={"code": raw_code},
                organization_id=org.id,
            )
            return RegisterResponse(
                organization=OrganizationBrief(id=org.id, name=org.name, slug=org.slug),
                email=admin.email,
                registration_key=raw_registration_key,
            )

        @post("/resume-registration", status_code=200)
        async def resume_registration(
            self, db_session: AsyncSession, data: RegistrationKeyRequest
        ) -> RegistrationResumeResponse:
            row = await db_session.execute(
                select(User)
                .join(OnboardingToken, OnboardingToken.user_id == User.id)
                .where(
                    OnboardingToken.token_hash == hash_token(data.registration_key),
                    OnboardingToken.used_at.is_(None),
                    OnboardingToken.expires_at > utcnow(),
                    User.role_code == "admin",
                    User.status == UserStatus.pending,
                )
            )
            user = row.scalar_one_or_none()
            if user is None:
                raise NotFoundError("Pending registration not found")
            return RegistrationResumeResponse(email=user.email)

        @post("/resend-verification", status_code=200)
        async def resend_verification(
            self, db_session: AsyncSession, data: ResendVerificationRequest
        ) -> ResendVerificationResponse:
            user = await db_session.scalar(
                select(User)
                .where(
                    User.email == data.email.strip().lower(),
                    User.role_code == "admin",
                    User.status == UserStatus.pending,
                )
                .limit(1)
            )
            if user is not None:
                org = await db_session.get(Organization, user.organization_id)
                if org is not None:
                    code = f"{secrets.randbelow(1_000_000):06d}"
                    for stale in await db_session.scalars(
                        select(EmailVerificationChallenge).where(
                            EmailVerificationChallenge.user_id == user.id,
                            EmailVerificationChallenge.used_at.is_(None),
                        )
                    ):
                        stale.used_at = utcnow()
                    db_session.add(
                        EmailVerificationChallenge(
                            user_id=user.id,
                            code_hash=hashlib.sha256(code.encode()).hexdigest(),
                            expires_at=utcnow()
                            + timedelta(minutes=get_settings().email_verification_code_ttl_minutes),
                        )
                    )
                    await enqueue_email(
                        db_session,
                        recipient=user.email,
                        template="email_verification",
                        values={"ttl_minutes": get_settings().email_verification_code_ttl_minutes},
                        secret_values={"code": code},
                        organization_id=org.id,
                    )
            return ResendVerificationResponse()

        @post("/verify-email", status_code=200)
        async def verify_email(
            self, db_session: AsyncSession, data: VerifyEmailRequest
        ) -> VerifyEmailResponse:
            challenge = await db_session.scalar(
                select(EmailVerificationChallenge)
                .join(User, User.id == EmailVerificationChallenge.user_id)
                .join(Organization, Organization.id == User.organization_id)
                .where(
                    User.email == data.email.strip().lower(),
                    User.role_code == "admin",
                    User.status == UserStatus.pending,
                    Organization.status == OrganizationStatus.active,
                    EmailVerificationChallenge.used_at.is_(None),
                )
                .order_by(EmailVerificationChallenge.created_at.desc())
                .limit(1)
                .with_for_update(of=(EmailVerificationChallenge, User))
            )
            if challenge is None:
                raise NotFoundError("Verification code is invalid or expired")
            user = await db_session.get(User, challenge.user_id)
            if user is None:
                raise NotFoundError("Verification code is invalid or expired")
            org = await db_session.get(Organization, user.organization_id)
            if org is None:
                raise NotFoundError("Verification code is invalid or expired")
            if challenge.expires_at <= utcnow() or challenge.attempts >= 5:
                if challenge.attempts >= 5 and challenge.used_at is None:
                    challenge.used_at = utcnow()
                    await db_session.flush()
                raise NotFoundError("Verification code is invalid or expired")
            challenge.attempts += 1
            digest = hashlib.sha256(data.code.encode()).hexdigest()
            if not hmac.compare_digest(challenge.code_hash, digest):
                if challenge.attempts >= 5:
                    challenge.used_at = utcnow()
                await db_session.flush()
                await db_session.commit()
                raise ValidationError("Verification code is invalid")
            challenge.used_at = utcnow()
            user.status = UserStatus.active
            user.last_login_at = utcnow()
            org = await db_session.get(Organization, user.organization_id)
            if org is None:
                raise NotFoundError("Organization not found")
            await db_session.flush()
            record_action(
                db_session,
                organization_id=org.id,
                actor_id=user.id,
                action="user.email_verified",
                target_type="user",
                target_id=user.id,
                changes={"status": "active"},
            )
            emit_event(
                db_session,
                "user.email_verified",
                aggregate_type="user",
                aggregate_id=user.id,
                actor_id=user.id,
                organization_id=org.id,
                payload={"email": user.email},
            )
            pair = _pair(user)
            pending_tasks = list(
                await db_session.scalars(
                    select(EmailTask)
                    .where(
                        EmailTask.template == "email_verification",
                        EmailTask.recipient_email == user.email,
                        EmailTask.status == EmailStatus.pending,
                    )
                    .with_for_update()
                )
            )
            for task in pending_tasks:
                task.status = EmailStatus.suppressed
                task.last_error = "verification completed"
            return VerifyEmailResponse(
                organization=OrganizationBrief(
                    id=user.organization_id,
                    name=org.name,
                    slug=org.slug,
                ),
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
            result = await sign_in_user(db_session, user)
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

        @post(
            "/refresh",
            status_code=200,
            summary="Renew the token pair",
            description=(
                "Exchanges a valid refresh token for a new pair. Not subject to the sign-in attempt limit: "
                "the token is signed, so there is nothing to guess, and the app calls it on every page load."
            ),
            opt={SKIP_RATE_LIMIT_OPT: True},
        )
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
