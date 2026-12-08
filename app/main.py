"""Litestar application factory."""

import logging
from functools import partial
from typing import Any

from advanced_alchemy.extensions.litestar import (
    AsyncSessionConfig,
    SQLAlchemyAsyncConfig,
    SQLAlchemyPlugin,
)
from litestar import Litestar, Request, Router
from litestar.config.cors import CORSConfig
from litestar.di import Provide
from litestar.logging import LoggingConfig
from litestar.middleware.rate_limit import RateLimitConfig
from litestar.openapi import OpenAPIConfig
from litestar.openapi.plugins import SwaggerRenderPlugin
from litestar.stores.base import Store
from litestar.stores.memory import MemoryStore
from litestar.stores.redis import RedisStore
from litestar.stores.registry import StoreRegistry
from pydantic import ValidationError as SettingsValidationError

from app.config import Settings, get_settings
from app.core import log_redaction
from app.core.auth import API_PREFIX, build_jwt_auth
from app.core.errors import EXCEPTION_HANDLERS
from app.core.middleware import DeliveryMiddleware, RequestIdMiddleware
from app.core.permissions import CurrentUser
from app.db.session import get_engine
from app.domains.access.controller import AccessController
from app.domains.ai.controller import AIController, AIStreamController
from app.domains.ai.pii.lifespan import ner_lifespan
from app.domains.analytics.ai_controller import AIAnalyticsController
from app.domains.analytics.ai_store import close_clickhouse
from app.domains.analytics.controller import AnalyticsController, DashboardController, GamificationController
from app.domains.assignments.controller import AssignmentController, AttemptController
from app.domains.assistant.controller import (
    AIProviderSettingsController,
    AssistantController,
    AssistantExtrasController,
    AssistantQuotaController,
    EscalationController,
)
from app.domains.audit.controller import AuditController
from app.domains.auth.controller import SKIP_RATE_LIMIT_OPT, SessionController, build_auth_controller
from app.domains.calendar.controller import CalendarController
from app.domains.calendar.google_controller import CalendarGoogleController
from app.domains.courses.controller import CatalogController, CourseController
from app.domains.departments.controller import DepartmentController
from app.domains.departments.memberships_controller import MembershipLimitsController
from app.domains.kb.controller import KnowledgeIndexController, LessonDocumentController
from app.domains.kb.search_controller import KnowledgeSearchController
from app.domains.knowledge_base.agent_controller import KBAgentController
from app.domains.knowledge_base.ai_controller import KBAIController
from app.domains.knowledge_base.documents_controller import KBDocumentController, KBLookupController
from app.domains.knowledge_base.personal_controller import KBPersonalController
from app.domains.knowledge_base.proposals_controller import KBCollabInternalController, KBProposalController
from app.domains.knowledge_base.spaces_controller import KBSpaceController
from app.domains.lessons.controller import LessonController
from app.domains.lessons.video_controller import LessonVideoController
from app.domains.notifications.controller import NotificationController, NotificationTemplateController
from app.domains.offline.controller import OfflineController
from app.domains.projects.controller import EmployeeProjectsController, ProjectController
from app.domains.system.controller import SystemController
from app.domains.transcription.config import TranscriptionSettings
from app.domains.transcription.controller import build_transcription_controller
from app.domains.transcription.meeting_controller import build_meeting_transcript_controller
from app.domains.transcription.meeting_jobs import lifespan as transcription_lifespan
from app.domains.transcription.project_recordings import build_project_recording_controller
from app.domains.transcription.service import TranscriptionService
from app.domains.users.controller import EmployeeController, MeController
from app.domains.web.static import build_static_handlers
from app.domains.workspaces.controller import WorkspaceController


def provide_current_user(request: Request[CurrentUser, Any, Any]) -> CurrentUser:
    return request.user


def _client_identifier(request: Request[Any, Any, Any]) -> str:
    host = request.client.host if request.client else "anonymous"
    return f"{host}:{request.scope['path']}"


def _stores(settings: Settings) -> StoreRegistry:
    rate_store: Store
    if settings.redis_url:
        rate_store = RedisStore.with_client(url=settings.redis_url, namespace="edtech:rate_limit")
    else:
        rate_store = MemoryStore()
    return StoreRegistry(stores={"rate_limit": rate_store})


def create_app(settings: Settings | None = None) -> Litestar:
    settings = settings or get_settings()
    jwt_auth = build_jwt_auth(settings)
    try:
        transcription = TranscriptionService(TranscriptionSettings(), settings.kafka_bootstrap_servers)
    except SettingsValidationError:
        logging.getLogger(__name__).warning("Invalid transcription settings; transcription is unavailable")
        transcription = None

    rate_limit = RateLimitConfig(
        rate_limit=("minute", settings.rate_limit_attempts),
        identifier_for_request=_client_identifier,
        exclude_opt_key=SKIP_RATE_LIMIT_OPT,
        store="rate_limit",
        set_rate_limit_headers=True,
    )

    api = Router(
        path=API_PREFIX,
        route_handlers=[
            SystemController,
            AccessController,
            build_auth_controller(rate_limit),
            SessionController,
            MeController,
            EmployeeController,
            DepartmentController,
            MembershipLimitsController,
            ProjectController,
            EmployeeProjectsController,
            WorkspaceController,
            CatalogController,
            CourseController,
            LessonController,
            LessonVideoController,
            AssignmentController,
            AttemptController,
            OfflineController,
            DashboardController,
            AnalyticsController,
            GamificationController,
            AIAnalyticsController,
            NotificationTemplateController,
            NotificationController,
            AuditController,
            AIController,
            AIStreamController,
            AssistantController,
            EscalationController,
            AssistantQuotaController,
            AssistantExtrasController,
            AIProviderSettingsController,
            LessonDocumentController,
            KnowledgeIndexController,
            KnowledgeSearchController,
            KBSpaceController,
            KBDocumentController,
            KBLookupController,
            KBPersonalController,
            KBAgentController,
            KBProposalController,
            KBAIController,
            KBCollabInternalController,
            CalendarController,
            CalendarGoogleController,
            build_transcription_controller(transcription),
            build_meeting_transcript_controller(transcription),
            build_project_recording_controller(transcription),
        ],
    )

    db_config = SQLAlchemyAsyncConfig(
        engine_instance=get_engine(),
        before_send_handler="autocommit",
        session_config=AsyncSessionConfig(expire_on_commit=False),
        session_dependency_key="db_session",
        create_all=False,
    )

    return Litestar(
        lifespan=[*([partial(transcription_lifespan, transcription)] if transcription else []), ner_lifespan],
        on_shutdown=[close_clickhouse],
        route_handlers=[api, *build_static_handlers(settings)],
        plugins=[SQLAlchemyPlugin(config=db_config)],
        dependencies={"current_user": Provide(provide_current_user, sync_to_thread=False)},
        middleware=[DeliveryMiddleware(settings), RequestIdMiddleware(), jwt_auth.middleware],
        exception_handlers=EXCEPTION_HANDLERS,
        cors_config=CORSConfig(
            allow_origins=settings.cors_origin_list,
            allow_headers=["*"],
            allow_credentials=settings.cors_origin_list != ["*"],
            expose_headers=[
                "X-App-Version",
                "X-Min-Client-Version",
                "ETag",
                "X-Request-ID",
                "Content-Disposition",
            ],
        ),
        openapi_config=OpenAPIConfig(
            title="EdTech LMS API",
            version="1.0.0",
            path=f"{API_PREFIX}/schema",
            render_plugins=[SwaggerRenderPlugin()],
            components=[jwt_auth.openapi_components],
            security=[jwt_auth.security_requirement],
        ),
        stores=_stores(settings),
        logging_config=LoggingConfig(
            root={"level": "DEBUG" if settings.debug else "INFO", "handlers": ["queue_listener"]},
            log_exceptions="debug" if settings.debug else "never",
        ),
        request_max_body_size=max(
            settings.csv_max_file_size_bytes,
            settings.lesson_image_max_file_size_bytes,
            settings.ai_message_max_bytes,
        )
        + 1024 * 1024,
        debug=settings.debug,
    )


logging.getLogger("aiokafka").setLevel(logging.WARNING)
log_redaction.install()

app = create_app()
