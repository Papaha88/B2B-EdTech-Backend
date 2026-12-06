from typing import Any

from litestar.testing import AsyncTestClient

from app.config import get_settings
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
    org = await register(client, "Ромашка & Co", email="boss@example.com")
    assert org.slug == "romashka-co"
    me = (await client.get("/api/v1/me", headers=org.h)).json()
    assert me["role_code"] == "admin" and me["status"] == "active" and me["email"] == "boss@example.com"

    second = await register(client, "Ромашка & Co")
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


async def test_onboarding_flow(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    user = await org.invite("New.Hire@Example.com", position="QA")
    assert user["status"] == "pending" and user["email"] == "new.hire@example.com"

    # pending user cannot log in, there is no password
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


async def test_email_is_unique_across_organizations(client: AsyncTestClient[Any]) -> None:
    alpha = await register(client, "Alpha")
    beta = await register(client, "Beta")
    await alpha.invite("person@example.com")

    duplicate = await client.post(
        "/api/v1/employees",
        json={"email": "Person@Example.com", "first_name": "A", "last_name": "B"},
        headers=beta.h,
    )
    assert duplicate.status_code == 409, duplicate.text

    duplicate_registration = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Other",
            "admin_email": "Person@Example.com",
            "admin_password": "Secret123",
            "admin_first_name": "A",
            "admin_last_name": "B",
        },
    )
    assert duplicate_registration.status_code == 409, duplicate_registration.text

    pair = await _activate(client, "person@example.com", "Secret123")
    assert await _orgs(client, pair["access_token"]) == [(alpha.id, True)]
    login = await client.post(
        "/api/v1/auth/login", json={"email": "Person@Example.com", "password": "Secret123"}
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    assert await _orgs(client, token) == [(alpha.id, True)]
    switched = await client.post(
        "/api/v1/auth/session/switch", json={"organization_id": beta.id}, headers=bearer(token)
    )
    assert switched.status_code == 404
    wrong_organization = await client.post(
        "/api/v1/auth/login",
        json={"email": "person@example.com", "password": "Secret123", "organization_slug": beta.slug},
    )
    assert wrong_organization.status_code == 401


async def test_self_deletion_releases_email_and_invalidates_tokens(client: AsyncTestClient[Any]) -> None:
    org = await register(client, "Alpha")
    email = "self-delete@example.com"
    employee = await org.invite(email)
    tokens = await _activate(client, email, "Secret123")
    headers = bearer(tokens["access_token"])

    denied = await client.request("DELETE", "/api/v1/me", json={"password": "Other1234"}, headers=headers)
    assert denied.status_code == 401, denied.text
    assert (await client.get("/api/v1/me", headers=headers)).status_code == 200

    erased = await client.request("DELETE", "/api/v1/me", json={"password": "Secret123"}, headers=headers)
    assert erased.status_code == 204, erased.text
    assert (await client.get("/api/v1/me", headers=headers)).status_code == 401
    refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 401

    other_org = await register(client, "Beta")
    replacement = await other_org.invite(email)
    assert replacement["id"] != employee["id"]
