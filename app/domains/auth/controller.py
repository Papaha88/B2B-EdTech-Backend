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
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import AuthenticationError, ConflictError, NotFoundError, ValidationError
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
from app.db.base import EmailStatus, UserStatus, utcnow
from app.db.models import (
    EmailTask,
    EmailVerificationChallenge,
    OnboardingToken,
    Organization,
    PendingRegistration,
    User,
)
from app.domains.auth.service import (
    SignIn,
    linked_accounts,
    linked_after_password_set,
    load_active_user,
    sign_in,
    switch_organization,
)
from app.domains.notifications.email import enqueue_email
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
    email: Email
    registration_key: str
    verification_required: bool = True


class VerifyEmailRequest(Schema, kw_only=True):
    email: Email
    code: Annotated[str, msgspec.Meta(pattern=r"^\d{6}$")]


class ResendVerificationRequest(Schema, kw_only=True):
    email: Email


class ResumeRegistrationRequest(Schema, kw_only=True):
    registration_key: Annotated[str, msgspec.Meta(min_length=32, max_length=128)]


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
    if (
        token.used_at is not None
        or token.expires_at <= utcnow()
        or user.status == UserStatus.blocked
        or user.password_hash is not None
    ):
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
                select(User.id).where(User.email == email, User.role_code == "admin").limit(1)
            )
            pending = await db_session.scalar(
                select(PendingRegistration.id)
                .where(
                    PendingRegistration.email == email,
                    PendingRegistration.expires_at > utcnow(),
                )
                .limit(1)
            )
            if existing or pending:
                raise ConflictError(
                    "An administrator with this email already exists",
                    errors=[{"field": "admin_email", "code": "EMAIL_TAKEN"}],
                )
            registration_key = secrets.token_urlsafe(32)
            registration = PendingRegistration(
                organization_name=data.organization_name.strip(),
                email=email,
                registration_key=hash_token(registration_key),
                password_hash=await hash_password(data.admin_password),
                first_name=data.admin_first_name.strip(),
                last_name=data.admin_last_name.strip(),
                expires_at=utcnow() + timedelta(minutes=get_settings().email_verification_code_ttl_minutes),
            )
            db_session.add(registration)
            await db_session.flush()
            raw_code = f"{secrets.randbelow(1_000_000):06d}"
            challenge = EmailVerificationChallenge(
                registration_id=registration.id,
                code_hash=hashlib.sha256(raw_code.encode()).hexdigest(),
                expires_at=utcnow() + timedelta(minutes=get_settings().email_verification_code_ttl_minutes),
            )
            stale_challenges = list(
                await db_session.scalars(
                    select(EmailVerificationChallenge).where(
                        EmailVerificationChallenge.registration_id == registration.id,
                        EmailVerificationChallenge.used_at.is_(None),
                    )
                )
            )
            for stale in stale_challenges:
                stale.used_at = utcnow()
            db_session.add(challenge)
            await enqueue_email(
                db_session,
                recipient=email,
                template="email_verification",
                values={"ttl_minutes": get_settings().email_verification_code_ttl_minutes},
                secret_values={"code": raw_code},
                organization_id=None,
            )
            return RegisterResponse(email=email, registration_key=registration_key)

        @post("/resume-registration", status_code=200)
        async def resume_registration(
            self, db_session: AsyncSession, data: ResumeRegistrationRequest
        ) -> dict[str, str | bool]:
            registration = await db_session.scalar(
                select(PendingRegistration).where(
                    PendingRegistration.registration_key == hash_token(data.registration_key),
                    PendingRegistration.expires_at > utcnow(),
                )
            )
            if registration is None:
                raise NotFoundError("Registration is invalid or expired")
            return {"email": registration.email, "verification_required": True}

        @post("/resend-verification", status_code=202)
        async def resend_verification(
            self, db_session: AsyncSession, data: ResendVerificationRequest
        ) -> dict[str, bool]:
            email = data.email.strip().lower()
            registration = await db_session.scalar(
                select(PendingRegistration)
                .where(PendingRegistration.email == email, PendingRegistration.expires_at > utcnow())
                .order_by(PendingRegistration.created_at.desc())
                .limit(1)
                .with_for_update()
            )
            if registration is None:
                return {"accepted": True}
            latest = await db_session.scalar(
                select(EmailVerificationChallenge.created_at)
                .where(EmailVerificationChallenge.registration_id == registration.id)
                .order_by(EmailVerificationChallenge.created_at.desc())
                .limit(1)
            )
            if latest is not None and latest > utcnow() - timedelta(seconds=60):
                raise ConflictError("Please wait before requesting another verification email")
            raw_code = f"{secrets.randbelow(1_000_000):06d}"
            active = list(
                await db_session.scalars(
                    select(EmailVerificationChallenge)
                    .where(
                        EmailVerificationChallenge.registration_id == registration.id,
                        EmailVerificationChallenge.used_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            for challenge in active:
                challenge.used_at = utcnow()
            db_session.add(
                EmailVerificationChallenge(
                    registration_id=registration.id,
                    code_hash=hashlib.sha256(raw_code.encode()).hexdigest(),
                    expires_at=registration.expires_at,
                )
            )
            await enqueue_email(
                db_session,
                recipient=email,
                template="email_verification",
                values={"ttl_minutes": get_settings().email_verification_code_ttl_minutes},
                secret_values={"code": raw_code},
                organization_id=None,
            )
            return {"accepted": True}

        @post("/verify-email", status_code=200)
        async def verify_email(
            self, db_session: AsyncSession, data: VerifyEmailRequest
        ) -> VerifyEmailResponse:
            challenge = await db_session.scalar(
                select(EmailVerificationChallenge)
                .where(
                    EmailVerificationChallenge.registration_id.is_not(None),
                    EmailVerificationChallenge.used_at.is_(None),
                )
                .join(
                    PendingRegistration, PendingRegistration.id == EmailVerificationChallenge.registration_id
                )
                .where(PendingRegistration.email == data.email.strip().lower())
                .order_by(EmailVerificationChallenge.created_at.desc())
                .limit(1)
                .with_for_update(of=EmailVerificationChallenge)
            )
            if challenge is None:
                raise NotFoundError("Verification code is invalid or expired")
            registration = await db_session.scalar(
                select(PendingRegistration)
                .where(PendingRegistration.id == challenge.registration_id)
                .with_for_update()
            )
            if registration is None or registration.expires_at <= utcnow():
                raise NotFoundError("Verification code is invalid or expired")
            if challenge.expires_at <= utcnow() or challenge.attempts >= 5:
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
            org, user = await register_organization(
                db_session,
                organization_name=registration.organization_name,
                admin_email=registration.email,
                admin_password=registration.password_hash,
                admin_first_name=registration.first_name,
                admin_last_name=registration.last_name,
                admin_status=UserStatus.active,
                password_is_hashed=True,
            )
            await db_session.execute(
                delete(EmailVerificationChallenge).where(
                    EmailVerificationChallenge.registration_id == registration.id
                )
            )
            await db_session.delete(registration)
            user.last_login_at = utcnow()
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
