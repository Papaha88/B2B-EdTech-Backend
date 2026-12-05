from typing import Any

from litestar.testing import AsyncTestClient
from sqlalchemy import select

from app.config import get_settings
from app.db.base import EmailStatus
from app.db.models import EmailTask, EmailVerificationChallenge, Organization, PendingRegistration, User
from app.db.session import get_sessionmaker
from app.domains.notifications.email import build_message
from app.main import create_app
from tests.conftest import bearer, events, onboarding_token, register


async def test_health_version_plans(client: AsyncTestClient[Any]) -> None:
    r = await client.get("/api/v1/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert r.headers["x-app-version"] == "dev"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-request-id"]
    v = (await client.get("/api/v1/version")).json()
    assert v["api_version"] == "v1" and v["min_client_version"] is None
    plans = (await client.get("/api/v1/plans")).json()
    assert [p["code"] for p in plans] == ["free", "starter", "team", "business", "enterprise"]
    limits = {
        p["code"]: (p["ai_requests_per_day"], p["ai_quota_scope"], p["ai_custom_provider"]) for p in plans
    }
    assert limits == {
        "free": (10, "company", False),
        "starter": (30, "employee", False),
        "team": (100, "employee", False),
        "business": (300, "employee", True),
        "enterprise": (300, "employee", True),
    }
    assert [p["price_monthly_rub"] for p in plans] == [0, 2990, 9990, 24990, None]


async def test_openapi_schema_renders(client: AsyncTestClient[Any]) -> None:
    r = await client.get("/api/v1/schema/openapi.json")
    assert r.status_code == 200, r.text
    schema = r.json()
    assert "/api/v1/lessons/{lesson_id}/blocks" in schema["paths"]
    assert "BearerToken" in schema["components"]["securitySchemes"]


async def test_error_format_and_request_id(client: AsyncTestClient[Any]) -> None:
    r = await client.get("/api/v1/me", headers={"X-Request-ID": "req-12345678"})
    assert r.status_code == 401
    body = r.json()
    assert body["code"] == "AUTHENTICATION_ERROR"
    assert body["status"] == 401
    assert body["type"].endswith("/authentication_error")
    r = await client.get("/api/v1/nope")
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"


async def test_validation_error_is_422(client: AsyncTestClient[Any]) -> None:
    r = await client.post("/api/v1/auth/register", json={"organization_name": "x"})
    assert r.status_code == 422
    assert r.json()["code"] == "VALIDATION_ERROR"


async def test_register_login_refresh_me(client: AsyncTestClient[Any]) -> None:
    pending = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Ромашка & Co",
            "admin_email": "boss@example.com",
            "admin_password": "Secret123",
            "admin_first_name": "Ada",
            "admin_last_name": "Admin",
        },
    )
    assert pending.status_code == 201
    assert pending.json()["verification_required"] is True
    assert "access_token" not in pending.json()
    registration_key = pending.json()["registration_key"]
    resumed = await client.post(
        "/api/v1/auth/resume-registration", json={"registration_key": registration_key}
    )
    assert resumed.status_code == 200
    assert resumed.json() == {"email": "boss@example.com", "verification_required": True}
    assert (
        await client.post("/api/v1/auth/resume-registration", json={"registration_key": "x"})
    ).status_code == 422
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(User.id).where(User.email == "boss@example.com")) is None
        assert (
            await session.scalar(select(Organization.id).where(Organization.name == "Ромашка & Co")) is None
        )
        assert await session.scalar(
            select(PendingRegistration.id).where(PendingRegistration.email == "boss@example.com")
        )
    async with get_sessionmaker()() as session:
        email_task = await session.scalar(
            select(EmailTask).where(
                EmailTask.recipient_email == "boss@example.com",
                EmailTask.template == "email_verification",
            )
        )
        assert email_task is not None
        email_body = build_message(email_task).get_body(preferencelist=("plain",)).get_content()
        assert "Your email confirmation code is ." not in email_body
        assert "expires in 15 minutes." in email_body
    assert (
        await client.post("/api/v1/auth/login", json={"email": "boss@example.com", "password": "Secret123"})
    ).status_code == 401
    async with get_sessionmaker()() as session:
        challenge = await session.scalar(
            select(EmailVerificationChallenge)
            .join(PendingRegistration, PendingRegistration.id == EmailVerificationChallenge.registration_id)
            .where(PendingRegistration.email == "boss@example.com")
        )
        assert challenge is not None
        registration = await session.scalar(
            select(PendingRegistration).where(PendingRegistration.email == "boss@example.com")
        )
        assert registration is not None and registration.registration_key != registration_key
        challenge.expires_at = challenge.created_at
        await session.commit()
    expired = await client.post(
        "/api/v1/auth/verify-email", json={"email": "boss@example.com", "code": "000000"}
    )
    assert expired.status_code == 404

    wrong_email = "wrong-code@example.com"
    wrong_registration = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Wrong code company",
            "admin_email": wrong_email,
            "admin_password": "Secret123",
            "admin_first_name": "Ada",
            "admin_last_name": "Admin",
        },
    )
    assert wrong_registration.status_code == 201
    for attempt in range(5):
        wrong = await client.post(
            "/api/v1/auth/verify-email", json={"email": wrong_email, "code": f"{attempt:06d}"}
        )
        assert wrong.status_code == 422
    locked = await client.post("/api/v1/auth/verify-email", json={"email": wrong_email, "code": "123456"})
    assert locked.status_code == 404
    async with get_sessionmaker()() as session:
        wrong_challenge = await session.scalar(
            select(EmailVerificationChallenge)
            .join(PendingRegistration, PendingRegistration.id == EmailVerificationChallenge.registration_id)
            .where(PendingRegistration.email == wrong_email)
        )
        wrong_user = await session.scalar(select(User).where(User.email == wrong_email))
        assert wrong_challenge is not None and wrong_challenge.attempts == 5
        assert wrong_challenge.used_at is not None and wrong_user is None
    assert await events("user.email_verified") == []
    async with get_sessionmaker()() as session:
        verification_tasks = list(
            await session.scalars(
                select(EmailTask).where(
                    EmailTask.recipient_email == "wrong-code@example.com",
                    EmailTask.template == "email_verification",
                )
            )
        )
        assert verification_tasks and all(task.status == EmailStatus.pending for task in verification_tasks)

    org = await register(client, "Ромашка & Co", email="boss-verified@example.com")
    assert org.slug == "romashka-co"
    me = (await client.get("/api/v1/me", headers=org.h)).json()
    assert (
        me["role_code"] == "admin" and me["status"] == "active" and me["email"] == "boss-verified@example.com"
    )

    second = await register(client, "Ромашка & Co", email="second-boss@example.com")
    assert second.slug == "romashka-co-2"

    dup = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Other",
            "admin_email": "BOSS@example.com",
            "admin_password": "Secret123",
            "admin_first_name": "A",
            "admin_last_name": "B",
        },
    )
    assert dup.status_code == 409

    bad = await client.post(
        "/api/v1/auth/login",
        json={"email": "boss@example.com", "password": "wrong-pass1", "organization_slug": org.slug},
    )
    assert bad.status_code == 401 and bad.json()["detail"] == "Invalid credentials"
    ok = await client.post(
        "/api/v1/auth/login",
        json={"email": "Boss@Example.com", "password": "Secret123", "organization_slug": org.slug},
    )
    assert ok.status_code == 200
    pair = ok.json()
    assert pair["token_type"] == "bearer"

    # refresh token is not an access token and vice versa
    assert (await client.get("/api/v1/me", headers=bearer(pair["refresh_token"]))).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": pair["access_token"]})
    ).status_code == 401
    refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert refreshed.status_code == 200
    assert (
        await client.get("/api/v1/me", headers=bearer(refreshed.json()["access_token"]))
    ).status_code == 200

    patched = await client.patch("/api/v1/me", json={"first_name": "Grace", "position": "CTO"}, headers=org.h)
    assert patched.json()["first_name"] == "Grace" and patched.json()["position"] == "CTO"
    assert [e.event_type for e in await events("user.updated")] == ["user.updated"]
    assert len(await events("organization.created")) == 2
    assert len(await events("user.email_verified")) == 1
    already_verified = await client.post(
        "/api/v1/auth/verify-email", json={"email": "boss-verified@example.com", "code": "000000"}
    )
    assert already_verified.status_code == 404


async def test_onboarding_flow(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    user = await org.invite("New.Hire@Example.com", position="QA")
    assert user["status"] == "active" and user["email"] == "new.hire@example.com"

    # An invited user cannot log in until they set a password.
    r = await client.post(
        "/api/v1/auth/login",
        json={"email": "new.hire@example.com", "password": "12345678z", "organization_slug": org.slug},
    )
    assert r.status_code == 401

    token = await onboarding_token("new.hire@example.com")
    r = await client.post("/api/v1/auth/organization", json={"token": token})
    assert r.status_code == 200 and r.json() == {"organization_slug": org.slug}
    assert (await client.post("/api/v1/auth/organization", json={"token": "bogus"})).status_code == 404

    r = await client.post("/api/v1/auth/activate", json={"token": token, "password": "short"})
    assert r.status_code == 422
    r = await client.post("/api/v1/auth/activate", json={"token": token, "password": "Passw0rd!"})
    assert r.status_code == 200
    me = (await client.get("/api/v1/me", headers=bearer(r.json()["access_token"]))).json()
    assert me["status"] == "active" and me["role_code"] == "employee"
    login = await client.post(
        "/api/v1/auth/login", json={"email": "new.hire@example.com", "password": "Passw0rd!"}
    )
    assert login.status_code == 200

    # token is single-use
    assert (
        await client.post("/api/v1/auth/activate", json={"token": token, "password": "Passw0rd!"})
    ).status_code == 404
    assert (await client.post("/api/v1/auth/organization", json={"token": token})).status_code == 404

    # employee is not an admin
    assert (
        await client.get("/api/v1/departments", headers=bearer(r.json()["access_token"]))
    ).status_code == 403
    assert {e.event_type for e in await events()} >= {
        "user.invited",
        "user.activated",
        "notification.requested",
    }


async def test_blocked_user_loses_access(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    user, h = await org.employee("e1@example.com")
    assert (await client.get("/api/v1/me", headers=h)).status_code == 200
    r = await client.patch(f"/api/v1/employees/{user['id']}", json={"status": "blocked"}, headers=org.h)
    assert r.status_code == 200 and r.json()["status"] == "blocked"
    assert (await client.get("/api/v1/me", headers=h)).status_code == 401


async def test_rate_limit_on_auth_endpoints() -> None:
    settings = get_settings().model_copy(update={"rate_limit_attempts": 2})
    async with AsyncTestClient(app=create_app(settings)) as c:
        body = {"email": "x@example.com", "password": "Secret123", "organization_slug": "none"}
        codes = [(await c.post("/api/v1/auth/login", json=body)).status_code for _ in range(3)]
        assert codes == [401, 401, 429]
        r = await c.post("/api/v1/auth/login", json=body)
        assert r.json()["code"] == "RATE_LIMITED"
        assert (await c.get("/api/v1/health")).status_code == 200


async def test_client_version_gate() -> None:
    settings = get_settings().model_copy(update={"min_client_version": "1.4.0"})
    async with AsyncTestClient(app=create_app(settings)) as c:
        r = await c.get("/api/v1/plans", headers={"X-Client-Version": "1.3.9"})
        assert r.status_code == 426
        assert r.json()["code"] == "CLIENT_OUTDATED" and r.json()["min_client_version"] == "1.4.0"
        assert (await c.get("/api/v1/plans", headers={"X-Client-Version": "1.4.0"})).status_code == 200
        assert (await c.get("/api/v1/plans")).status_code == 200
        assert (await c.get("/api/v1/version", headers={"X-Client-Version": "0.1"})).status_code == 200
        assert r.headers["x-min-client-version"] == "1.4.0"


async def _activate(client: AsyncTestClient[Any], email: str, password: str) -> dict[str, Any]:
    r = await client.post(
        "/api/v1/auth/activate", json={"token": await onboarding_token(email), "password": password}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _orgs(client: AsyncTestClient[Any], access_token: str) -> list[tuple[str, bool]]:
    r = await client.get("/api/v1/auth/session/organizations", headers=bearer(access_token))
    assert r.status_code == 200, r.text
    return [(o["id"], o["current"]) for o in r.json()]


async def test_login_without_organization_and_switching(client: AsyncTestClient[Any]) -> None:
    alpha = await register(client, "Alpha", email="person@example.com")
    beta = await register(client, "Beta")
    gamma = await register(client, "Gamma")
    invited = await beta.invite("person@example.com")
    # Invitations issued before employees became active on invite still work.
    pending = await client.patch(
        f"/api/v1/employees/{invited['id']}", json={"status": "pending"}, headers=beta.h
    )
    assert pending.status_code == 200
    r = await client.post(
        "/api/v1/auth/organization", json={"token": await onboarding_token("person@example.com")}
    )
    assert r.status_code == 200 and r.json() == {"organization_slug": beta.slug}
    pair = await _activate(client, "person@example.com", "Secret123")
    await gamma.invite("person@example.com")
    other = await _activate(client, "person@example.com", "Other1234")

    # activation links accounts proven by the same password only
    assert sorted(await _orgs(client, pair["access_token"])) == sorted([(alpha.id, False), (beta.id, True)])
    assert await _orgs(client, other["access_token"]) == [(gamma.id, True)]

    # no organization in the request: the most recently used account with this password wins
    login = await client.post(
        "/api/v1/auth/login", json={"email": "Person@Example.com", "password": "Secret123"}
    )
    assert login.status_code == 200
    assert sorted(await _orgs(client, login.json()["access_token"])) == sorted(
        [(alpha.id, False), (beta.id, True)]
    )
    gamma_login = await client.post(
        "/api/v1/auth/login", json={"email": "person@example.com", "password": "Other1234"}
    )
    assert await _orgs(client, gamma_login.json()["access_token"]) == [(gamma.id, True)]
    bad = await client.post(
        "/api/v1/auth/login", json={"email": "person@example.com", "password": "Nope12345"}
    )
    assert bad.status_code == 401 and bad.json()["detail"] == "Invalid credentials"

    # switching stays within the verified set and survives refresh
    h = bearer(login.json()["access_token"])
    switched = await client.post("/api/v1/auth/session/switch", json={"organization_id": alpha.id}, headers=h)
    assert switched.status_code == 200
    me = (await client.get("/api/v1/me", headers=bearer(switched.json()["access_token"]))).json()
    assert me["role_code"] == "admin"
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": switched.json()["refresh_token"]}
    )
    assert sorted(await _orgs(client, refreshed.json()["access_token"])) == sorted(
        [(alpha.id, True), (beta.id, False)]
    )
    for target in (gamma.id, "00000000-0000-0000-0000-000000000000"):
        r = await client.post("/api/v1/auth/session/switch", json={"organization_id": target}, headers=h)
        assert r.status_code == 404
    # another organization's admin cannot hop into the person's account
    r = await client.post("/api/v1/auth/session/switch", json={"organization_id": alpha.id}, headers=beta.h)
    assert r.status_code == 404

    again = await client.post(
        "/api/v1/auth/login", json={"email": "person@example.com", "password": "Secret123"}
    )
    assert (alpha.id, True) in await _orgs(client, again.json()["access_token"])

    # legacy slug login pins the organization; a blocked account drops out of the set
    legacy = await client.post(
        "/api/v1/auth/login",
        json={"email": "person@example.com", "password": "Secret123", "organization_slug": beta.slug},
    )
    assert (beta.id, True) in await _orgs(client, legacy.json()["access_token"])
    beta_people = (await client.get("/api/v1/employees", headers=beta.h)).json()
    person = next(u for u in beta_people["items"] if u["email"] == "person@example.com")
    r = await client.patch(f"/api/v1/employees/{person['id']}", json={"status": "blocked"}, headers=beta.h)
    assert r.status_code == 200
    assert await _orgs(client, again.json()["access_token"]) == [(alpha.id, True)]
    r = await client.post(
        "/api/v1/auth/session/switch",
        json={"organization_id": beta.id},
        headers=bearer(again.json()["access_token"]),
    )
    assert r.status_code == 404
    pinned = await client.post(
        "/api/v1/auth/login",
        json={"email": "person@example.com", "password": "Secret123", "organization_slug": beta.slug},
    )
    assert pinned.status_code == 401 and pinned.json()["detail"] == "Account is not active"
