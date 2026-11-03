"""Litestar application factory."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any

from pathlib import Path

from litestar import Litestar, Router, get
from litestar.config.cors import CORSConfig
from litestar.exceptions import HTTPException, ValidationException
from litestar.openapi import OpenAPIConfig
from litestar.openapi.spec import Components, SecurityScheme

from app.api.analytics_controller import (
    AnalyticsController,
    DashboardController,
    LeaderboardController,
    PlansController,
    SubscriptionController,
)
from app.api.achievements_controller import AchievementsController
from app.api.assignments_controller import AssignmentsController, AttemptsController
from app.api.auth_controller import activate, login, onboarding_organization, refresh, register
from app.api.departments_controller import DepartmentsController
from app.api.courses_controller import CoursesController
from app.api.errors import AppError
from app.api.exception_handlers import (
    app_error_handler,
    http_error_handler,
    internal_error_handler,
)
from app.api.lessons_controller import LessonsController
from app.api.expansion_controller import AuditController, NotificationTemplatesController, UserRolesController
from app.api.users_controller import EmployeesController, MeController
from app.api.workspaces_controller import WorkspacesController
from app.api.catalog_controller import CatalogController
from app.api.ai_controller import AiController
from app.api.notifications_controller import NotificationsController
from app.api.offline_controller import OfflineController
from app.api.calendar_controller import CalendarController
from app.auth.jwt_auth import jwt_auth
from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import dispose_engine
from app.web.delivery import delivery_middleware, version_handler
from app.web.static import static_handlers


@get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@asynccontextmanager
async def lifespan(app: Litestar):
    yield
    await dispose_engine()


def _request_id_middleware(app: Any) -> Any:
    from litestar.middleware.base import AbstractMiddleware

    class RequestIdMiddleware(AbstractMiddleware):
        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            request_id = str(uuid.uuid4())
            scope["request_id"] = request_id
            from app.audit.service import set_request_id, reset_request_id
            token = set_request_id(request_id)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_request_id(token)

    return RequestIdMiddleware(app)


def _security_headers_middleware(app: Any) -> Any:
    from litestar.middleware.base import AbstractMiddleware

    class SecurityHeadersMiddleware(AbstractMiddleware):
        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            async def send_with_headers(message):
                if message["type"] == "http.response.start":
                    headers = message.setdefault("headers", [])
                    headers.append((b"x-content-type-options", b"nosniff"))
                    headers.append((b"x-frame-options", b"DENY"))
                    headers.append((b"referrer-policy", b"no-referrer"))
                await send(message)

            await self.app(scope, receive, send_with_headers)

    return SecurityHeadersMiddleware(app)


def create_app() -> Litestar:
    settings = get_settings()
    cors = CORSConfig(
        allow_origins=settings.cors_origins,
        allow_headers=["*"],
        # Let a cross-origin web client read the build/compatibility headers.
        expose_headers=["X-App-Version", "X-Min-Client-Version", "ETag"],
    )

    # Bearer security scheme so the Swagger UI shows the Authorize button.
    # The global requirement applies to every operation; endpoints excluded
    # from authentication in jwt_auth still work without a token.
    openapi_config = OpenAPIConfig(
        path=f"{settings.api_prefix}/schema",
        title=settings.app_name,
        version="1.0.1",
        components=[
            Components(
                security_schemes={
                    "BearerToken": SecurityScheme(
                        type="http",
                        description=(
                            "JWT access token from POST /api/v1/auth/login "
                            "(paste the token without the 'Bearer ' prefix)"
                        ),
                        scheme="bearer",
                        bearer_format="JWT",
                    )
                }
            )
        ],
        security=[{"BearerToken": []}],
    )

    from litestar.middleware.rate_limit import RateLimitConfig

    # Rate limit only the auth endpoints (brute-force protection, AC-07).
    # check_throttle_handler returning True means "check this request".
    auth_paths = (
        "/api/v1/auth/login",
        "/api/v1/auth/register",
        "/api/v1/auth/activate",
        "/api/v1/auth/organization",
        "/api/v1/auth/refresh",
    )

    async def _only_auth_paths(request) -> bool:
        return request.url.path in auth_paths

    rate_limit = RateLimitConfig(
        rate_limit=("minute", settings.rate_limit_attempts),
        check_throttle_handler=_only_auth_paths,
    )

    api = Router(
        path=settings.api_prefix,
        route_handlers=[
            health,
            register,
            login,
            activate,
            onboarding_organization,
            refresh,
            MeController,
            EmployeesController,
            DepartmentsController,
            WorkspacesController,
            CatalogController,
            CoursesController,
            LessonsController,
            NotificationTemplatesController,
            UserRolesController,
            AuditController,
            AssignmentsController,
            AttemptsController,
            DashboardController,
            AchievementsController,
            AnalyticsController,
            LeaderboardController,
            SubscriptionController,
            PlansController,
            AiController,
            NotificationsController,
            OfflineController,
            CalendarController,
            version_handler(settings),
        ],
    )
    route_handlers: list[Any] = [api]
    if settings.static_dir:
        # The built web client (PWA) is served from the same origin as the API.
        route_handlers += static_handlers(Path(settings.static_dir), settings.api_prefix)

    return Litestar(
        route_handlers=route_handlers,
        cors_config=cors,
        openapi_config=openapi_config,
        middleware=[
            delivery_middleware(settings),
            jwt_auth.middleware,
            _request_id_middleware,
            _security_headers_middleware,
            rate_limit.middleware,
        ],
        exception_handlers={
            AppError: app_error_handler,
            HTTPException: http_error_handler,
            ValidationException: http_error_handler,
            Exception: internal_error_handler,
        },
        lifespan=[lifespan],
        debug=settings.debug,
    )


app = create_app()

