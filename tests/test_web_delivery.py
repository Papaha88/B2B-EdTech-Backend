"""Web client delivery: static files, service worker/manifest headers, HTTPS,
cache policy and client/API version compatibility (docs/AGENTS.md §22)."""

from __future__ import annotations

from pathlib import Path

import pytest
from litestar.testing import TestClient

import main
from app.infrastructure.config import Settings
from app.web.delivery import is_outdated, parse_version
from app.web.static import cache_headers, resolve


def _build_dir(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "icons").mkdir()
    (root / "index.html").write_text("<!doctype html><title>app</title>", encoding="utf-8")
    (root / "sw.js").write_text("self.addEventListener('install',()=>{})", encoding="utf-8")
    (root / "manifest.webmanifest").write_text('{"name":"LMS"}', encoding="utf-8")
    (root / "assets" / "app-3f9a1c.js").write_text("console.log(1)", encoding="utf-8")
    (root / "assets" / "app-3f9a1c.css").write_text("body{}", encoding="utf-8")
    (root / "icons" / "icon-192.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    return root


def _client(monkeypatch, **overrides) -> TestClient:
    settings = Settings(_env_file=None, **overrides)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    return TestClient(app=main.create_app(), base_url="http://testserver.local")


class TestVersionHelpers:
    def test_parse(self):
        assert parse_version("1.4.0") == (1, 4, 0)
        assert parse_version("v2.1") == (2, 1)
        assert parse_version("3.0.0-beta.1") == (3, 0, 0)
        assert parse_version("") is None and parse_version("abc") is None and parse_version(None) is None

    def test_outdated(self):
        assert is_outdated("1.3.9", "1.4.0")
        assert is_outdated("1.4", "1.4.1")
        assert not is_outdated("1.4.0", "1.4.0")
        assert not is_outdated("1.4", "1.4.0")  # missing parts count as zero
        assert not is_outdated("2.0.0", "1.4.0")
        assert not is_outdated("1.10.0", "1.9.0")  # numeric, not lexical
        assert not is_outdated(None, "1.4.0") and not is_outdated("garbage", "1.4.0")
        assert not is_outdated("0.1.0", "")


class TestResolveAndCachePolicy:
    def test_resolution_rules(self, tmp_path):
        root = _build_dir(tmp_path)
        assert resolve(root, "/").rel == "index.html"
        assert resolve(root, "/sw.js").rel == "sw.js"
        assert resolve(root, "/assets/app-3f9a1c.js").rel == "assets/app-3f9a1c.js"
        spa = resolve(root, "/lessons/42/play")
        assert spa.rel == "index.html" and spa.spa_fallback
        assert resolve(root, "/assets/missing.js") is None  # never HTML for a file URL
        assert resolve(root, "/assets") .spa_fallback  # extension-less → client route
        for bad in ("/../outside.txt", "/%2e%2e/outside.txt", "/assets/../../outside.txt",
                    "/.env", "/assets/%2e%2e/%2e%2e/outside.txt", "/a\\b.js"):
            assert resolve(root, bad) is None, bad

    def test_cache_policy(self):
        assert cache_headers("sw.js") == {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"}
        assert cache_headers("service-worker.js")["Cache-Control"] == "no-cache"
        assert cache_headers("index.html") == {"Cache-Control": "no-cache"}
        assert cache_headers("manifest.webmanifest") == {"Cache-Control": "no-cache"}
        assert cache_headers("manifest.json") == {"Cache-Control": "no-cache"}
        assert "immutable" in cache_headers("assets/app-3f9a1c.js")["Cache-Control"]
        assert cache_headers("icons/icon-192.png") == {"Cache-Control": "no-cache"}
        # a worker nested under assets/ must still never be immutable
        assert cache_headers("assets/sw.js")["Cache-Control"] == "no-cache"


class TestStaticServing:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        with _client(monkeypatch, static_dir=str(_build_dir(tmp_path)), app_version="2026.10.1") as c:
            yield c

    def test_index_and_spa_routes_need_no_login_and_are_revalidated(self, client):
        for path in ("/", "/index.html", "/lessons/42/play", "/login"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers["content-type"].startswith("text/html")
            assert r.headers["cache-control"] == "no-cache"
            assert "<title>app</title>" in r.text

    def test_service_worker_headers(self, client):
        r = client.get("/sw.js")
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/javascript; charset=utf-8"  # no duplicated charset
        assert r.headers["content-type"].split(";")[0] == "text/javascript"
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["service-worker-allowed"] == "/"

    def test_manifest_content_type(self, client):
        r = client.get("/manifest.webmanifest")
        assert r.headers["content-type"].split(";")[0] == "application/manifest+json"
        assert r.headers["cache-control"] == "no-cache"

    def test_fingerprinted_assets_are_immutable(self, client):
        r = client.get("/assets/app-3f9a1c.js")
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert r.headers["content-type"].split(";")[0] == "text/javascript"
        assert client.get("/assets/app-3f9a1c.css").headers["content-type"].startswith("text/css")

    def test_icons_revalidate(self, client):
        r = client.get("/icons/icon-192.png")
        assert r.headers["content-type"] == "image/png"
        assert r.headers["cache-control"] == "no-cache"

    def test_etag_revalidation(self, client):
        first = client.get("/sw.js")
        etag = first.headers["etag"]
        again = client.get("/sw.js", headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.content == b""
        assert again.headers["cache-control"] == "no-cache" and again.headers["etag"] == etag
        assert client.get("/sw.js", headers={"If-None-Match": '"other"'}).status_code == 200

    def test_head_has_headers_and_no_body(self, client):
        r = client.head("/sw.js")
        assert r.status_code == 200 and r.content == b""
        assert r.headers["service-worker-allowed"] == "/"

    def test_missing_files_are_json_404_never_html(self, client):
        for path in ("/assets/missing.js", "/nope.png", "/.env", "/../outside.txt", "/%2e%2e/outside.txt"):
            r = client.get(path)
            assert r.status_code == 404, path
            assert r.json()["code"] == "NOT_FOUND"

    def test_api_stays_api(self, client):
        health = client.get("/api/v1/health")
        assert health.json() == {"status": "ok"}
        unknown = client.get("/api/v1/does-not-exist")
        assert unknown.status_code == 404 and unknown.json()["code"] == "NOT_FOUND"
        assert client.get("/api/v1/me").status_code == 401  # API still requires a token
        assert client.get("/api/v1/schema/openapi.json").status_code == 200

    def test_build_header_on_static_and_api(self, client):
        assert client.get("/").headers["x-app-version"] == "2026.10.1"
        assert client.get("/api/v1/health").headers["x-app-version"] == "2026.10.1"

    def test_static_is_off_by_default(self, monkeypatch):
        with _client(monkeypatch) as c:
            assert c.get("/").status_code == 404
            assert c.get("/api/v1/health").status_code == 200


class TestApiHeadersAndCompatibility:
    def test_api_responses_are_not_cacheable_and_carry_the_build(self, monkeypatch):
        with _client(monkeypatch, app_version="b42") as c:
            r = c.get("/api/v1/health")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-app-version"] == "b42"
        assert "x-min-client-version" not in r.headers

    def test_version_endpoint_is_public(self, monkeypatch):
        with _client(monkeypatch, app_version="b42", min_client_version="1.4.0") as c:
            r = c.get("/api/v1/version")
        body = r.json()
        assert r.status_code == 200
        assert body["app_version"] == "b42" and body["api_version"] == "v1"
        assert body["min_client_version"] == "1.4.0" and body["server_time"]
        assert r.headers["x-min-client-version"] == "1.4.0"

        with _client(monkeypatch) as c:
            assert c.get("/api/v1/version").json()["min_client_version"] is None

    def test_outdated_client_gets_426_on_api_calls(self, monkeypatch):
        with _client(monkeypatch, min_client_version="1.4.0") as c:
            old = c.get("/api/v1/me", headers={"X-Client-Version": "1.3.0"})
            assert old.status_code == 426
            body = old.json()
            assert body["code"] == "CLIENT_OUTDATED" and body["min_client_version"] == "1.4.0"
            assert old.headers["cache-control"] == "no-store"

            assert c.get("/api/v1/me", headers={"X-Client-Version": "1.4.0"}).status_code == 401
            assert c.get("/api/v1/me", headers={"X-Client-Version": "2.0"}).status_code == 401
            assert c.get("/api/v1/me").status_code == 401  # non-browser callers are not blocked
            assert c.get("/api/v1/me", headers={"X-Client-Version": "??"}).status_code == 401

    def test_outdated_client_can_still_ask_the_version_and_health(self, monkeypatch):
        with _client(monkeypatch, min_client_version="1.4.0") as c:
            headers = {"X-Client-Version": "0.1.0"}
            assert c.get("/api/v1/version", headers=headers).status_code == 200
            assert c.get("/api/v1/health", headers=headers).status_code == 200
            assert c.get("/api/v1/schema/openapi.json", headers=headers).status_code == 200

    def test_static_is_not_gated_by_client_version(self, monkeypatch, tmp_path):
        with _client(
            monkeypatch, static_dir=str(_build_dir(tmp_path)), min_client_version="9.0.0"
        ) as c:
            r = c.get("/sw.js", headers={"X-Client-Version": "1.0.0"})
        assert r.status_code == 200  # the update itself must always be downloadable

    def test_cors_lets_the_web_client_read_build_headers_and_send_its_own(self, monkeypatch):
        with _client(monkeypatch) as c:
            r = c.get("/api/v1/health", headers={"Origin": "https://app.example.com"})
            assert "x-app-version" in r.headers["access-control-expose-headers"].lower()
            pre = c.options(
                "/api/v1/health",
                headers={
                    "Origin": "https://app.example.com",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "authorization,x-client-version",
                },
            )
            assert pre.status_code in (200, 204)
            assert "x-client-version" in pre.headers["access-control-allow-headers"].lower() \
                or pre.headers["access-control-allow-headers"] == "*"


class TestHttps:
    def test_hsts_only_on_https_and_configurable(self, monkeypatch):
        with _client(monkeypatch, environment="production", jwt_secret="x" * 40) as c:
            assert "strict-transport-security" not in c.get("/api/v1/health").headers

        settings = Settings(_env_file=None, environment="production", jwt_secret="x" * 40)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        with TestClient(app=main.create_app(), base_url="https://testserver.local") as c:
            r = c.get("/api/v1/health")
        assert r.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"

        with _client(monkeypatch) as c:  # local environment: off by default
            assert "strict-transport-security" not in c.get("/api/v1/health").headers

        settings = Settings(_env_file=None, hsts_max_age_seconds=600)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        with TestClient(app=main.create_app(), base_url="https://testserver.local") as c:
            assert c.get("/api/v1/health").headers["strict-transport-security"].startswith("max-age=600")

    def test_http_is_redirected_when_enabled_except_health(self, monkeypatch):
        with _client(monkeypatch, https_redirect=True) as c:
            r = c.get("/api/v1/version?x=1", follow_redirects=False)
            assert r.status_code == 308
            assert r.headers["location"] == "https://testserver.local/api/v1/version?x=1"
            assert c.get("/api/v1/health", follow_redirects=False).status_code == 200  # probes stay plain

        settings = Settings(_env_file=None, https_redirect=True)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        with TestClient(app=main.create_app(), base_url="https://testserver.local") as c:
            assert c.get("/api/v1/version", follow_redirects=False).status_code == 200
