import uuid

from litestar import Litestar
from litestar.testing import AsyncTestClient

from app.config import get_settings
from app.main import create_app
from tests.conftest import register

LOW_LIMIT = 2
PAGE_LOADS = 15
PASSWORD = "Secret123"


def low_limit_app() -> Litestar:
    return create_app(get_settings().model_copy(update={"rate_limit_attempts": LOW_LIMIT}))


async def refresh_many(client: AsyncTestClient[Litestar], refresh_token: str, times: int) -> list[int]:
    codes: list[int] = []
    token = refresh_token
    for _ in range(times):
        r = await client.post("/api/v1/auth/refresh", json={"refresh_token": token})
        codes.append(r.status_code)
        if r.status_code == 200:
            body = r.json()
            assert body["access_token"] and body["refresh_token"]
            token = body["refresh_token"]
    return codes


async def test_refresh_is_never_rate_limited(client: AsyncTestClient[Litestar]) -> None:
    org = await register(client)
    async with AsyncTestClient(app=low_limit_app()) as c:
        codes = await refresh_many(c, org.refresh, PAGE_LOADS)
    assert codes == [200] * PAGE_LOADS


async def test_refresh_does_not_consume_login_attempts(client: AsyncTestClient[Litestar]) -> None:
    email = f"browse-{uuid.uuid4().hex[:8]}@example.com"
    org = await register(client, email=email)
    async with AsyncTestClient(app=low_limit_app()) as c:
        assert await refresh_many(c, org.refresh, PAGE_LOADS) == [200] * PAGE_LOADS
        login = await c.post(
            "/api/v1/auth/login",
            json={"email": email, "password": PASSWORD, "organization_slug": org.slug},
        )
        assert login.status_code == 200, login.text
        wrong = await c.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "Wrong1234", "organization_slug": org.slug},
        )
        assert wrong.status_code == 401, wrong.text


async def test_login_limit_still_applies_between_refreshes(client: AsyncTestClient[Litestar]) -> None:
    email = f"brute-{uuid.uuid4().hex[:8]}@example.com"
    org = await register(client, email=email)
    body = {"email": email, "password": "Wrong1234", "organization_slug": org.slug}
    async with AsyncTestClient(app=low_limit_app()) as c:
        codes: list[int] = []
        for _ in range(LOW_LIMIT + 1):
            assert await refresh_many(c, org.refresh, 3) == [200] * 3
            codes.append((await c.post("/api/v1/auth/login", json=body)).status_code)
        assert codes == [401] * LOW_LIMIT + [429]
        blocked = await c.post("/api/v1/auth/login", json=body)
        assert blocked.status_code == 429 and blocked.json()["code"] == "RATE_LIMITED"
