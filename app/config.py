"""Typed application settings loaded from the environment."""

import base64
import hashlib
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_INSECURE_SECRETS = {"", "change-me", "dev-secret-change-me"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    environment: Literal["local", "test", "production"] = "local"
    debug: bool = False
    cors_origins: str = "*"

    database_url: str = "postgresql+asyncpg://edtech:edtech@localhost:5432/edtech"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_echo: bool = False

    # Empty value -> in-memory stores (tests / single-process local runs).
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 14

    kafka_bootstrap_servers: str = "localhost:9092"
    kafka_topic_domain_events: str = "edtech.domain.events"
    kafka_outbox_poll_interval: float = 1.0
    kafka_outbox_batch_size: int = 100
    kafka_outbox_max_attempts: int = 5
    kafka_topic_partitions: int = 6
    kafka_topic_replication_factor: int = 1
    outbox_retention_days: int = 7

    clickhouse_host: str = "localhost"
    clickhouse_port: int = 8123
    clickhouse_user: str = "default"
    clickhouse_password: str = ""
    clickhouse_database: str = "edtech_analytics"
    clickhouse_batch_size: int = 500
    clickhouse_batch_interval: float = 5.0

    smtp_host: str = "smtp.yandex.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_sender_email: str = "no-reply@edtech.local"
    smtp_sender_name: str = "EdTech LMS"

    # Browser-facing frontend origin used by invitation and notification links.
    public_base_url: str = "http://localhost:5173"
    onboarding_token_ttl_hours: int = 72
    workspace_invite_ttl_hours: int = 72
    email_verification_code_ttl_minutes: int = 15

    csv_max_file_size_bytes: int = 5 * 1024 * 1024
    csv_max_rows: int = 10_000
    csv_auto_create_departments: bool = True

    lesson_image_max_file_size_bytes: int = 5 * 1024 * 1024
    lesson_image_storage_path: str = "uploads/lesson-images"
    lesson_video_max_file_size_bytes: int = Field(default=1024 * 1024 * 1024, ge=1, lt=2**31)
    lesson_video_storage_path: str = "uploads/lesson-videos"
    lesson_video_ticket_ttl_minutes: int = Field(default=240, ge=1)

    departments_max_depth: int = 10
    departments_max_per_org: int = 500

    rate_limit_attempts: int = 10

    worker_poll_interval: float = 2.0
    # Background loops run by `python -m app.workers`: empty WORKER_LOOPS = all of them.
    worker_loops: Annotated[list[str], NoDecode] = []
    worker_loops_exclude: Annotated[list[str], NoDecode] = []
    email_max_retries: int = 3
    email_retry_backoff_seconds: int = 30
    notification_retention_days: int = 30
    assignments_expire_overdue: bool = True

    # Admin AI agent (OpenAI-compatible API). Models and their input formats: AI_MODELS_FILE.
    ai_base_url: str = "https://api.a6api.vip/v1"
    ai_api_key: str = ""
    ai_models_file: str = "config/ai_models.toml"
    ai_request_timeout_seconds: float = 180.0
    ai_max_steps: int = 200
    ai_max_concurrent_runs: int = 20
    ai_attachment_max_bytes: int = 20 * 1024 * 1024
    ai_message_max_bytes: int = 50 * 1024 * 1024
    ai_max_files_per_message: int = 10
    ai_attachment_storage_path: str = "uploads/ai-attachments"
    ai_inline_document_chars: int = 40_000
    ai_tool_result_max_chars: int = 15_000
    ai_context_max_chars: int = 400_000
    ai_run_stale_after_seconds: int = 120
    ai_first_token_timeout_seconds: float = 60.0
    ai_stream_idle_timeout_seconds: float = 60.0
    ai_tool_timeout_seconds: float = 120.0
    ai_heartbeat_interval_seconds: float = 15.0
    ai_worker_drain_seconds: float = 60.0
    # 0 = warm the default model only when the AI worker starts.
    ai_warmup_idle_seconds: float = 600.0
    ai_web_search_url: str = "http://localhost:8080/search"
    ai_web_timeout_seconds: float = 20.0
    ai_web_max_response_bytes: int = 5 * 1024 * 1024
    ai_web_max_results: int = 5
    ai_web_page_chars: int = 12_000

    # Chat assistant for employees and admins (/ai/chat): synchronous answers over LMS materials.
    ai_assistant_timeout_seconds: float = 15.0
    ai_assistant_message_max_chars: int = 2000
    ai_assistant_selected_text_max_chars: int = 8000
    ai_assistant_history_messages: int = 10
    ai_assistant_context_chars: int = 16_000
    # work: answers outside company materials only for work/learning topics; any: every harmless topic
    ai_assistant_fallback_scope: Literal["work", "any"] = "work"
    ai_escalation_max_per_hour: int = 10
    # answer log (prompt/response texts) is deleted after this many days; 0 = keep forever
    ai_chat_log_retention_days: int = 90
    # Tariff quotas are counted per day; the day starts at midnight UTC+offset (3 = Moscow).
    ai_quota_utc_offset_hours: int = 3
    ai_response_sla_ms: int = 7000
    # AES-256 key (32 bytes, base64) for API keys of custom AI providers; required in production.
    ai_secrets_key: str = ""
    # Local development only: allow http:// and private addresses for custom AI endpoints.
    ai_custom_provider_allow_insecure: bool = False
    # Personal data is replaced with labels before any text reaches an AI provider (fail-closed).
    # off: only for synthetic data, forbidden in production.
    ai_pii_mode: Literal["mask", "off"] = "mask"
    # AES-256 key (32 bytes, base64) for label maps of AI dialogs; without it in production
    # every AI request is blocked (fail-closed).
    ai_pii_key: str = ""
    ai_pii_map_ttl_days: int = 30
    # Background self-update of agent rules and skills from finished agent dialogs (worker loop `agent_memory`).
    ai_memory_enabled: bool = True
    ai_memory_model: str = ""
    ai_memory_idle_seconds: int = 600
    ai_memory_poll_seconds: float = 60.0
    ai_memory_batch_runs: int = 20
    ai_memory_dialog_chars: int = 8000
    ai_memory_input_chars: int = 60_000
    ai_memory_rules_max_chars: int = 4000
    ai_memory_shared_min_users: int = 2
    ai_memory_org_min_spaces: int = 3
    ai_memory_org_interval_seconds: int = 86_400
    ai_memory_window_days: int = 7
    ai_pii_ner_processes: int = 1
    ai_pii_ner_timeout_seconds: float = 5.0
    # first model load in a cold (or CPU-starved) worker process; not counted against request timeouts
    ai_pii_ner_load_timeout_seconds: float = 60.0
    ai_pii_detection_cache_ttl_seconds: int = 7 * 24 * 3600

    # Knowledge index (RAG): lesson chunks in PostgreSQL (pgvector + full-text search).
    # Empty AI_EMBEDDING_MODEL -> full-text search only (no calls to the embeddings API).
    ai_embedding_model: str = "text-embedding-3-small"
    ai_embedding_batch_size: int = 64
    ai_embedding_timeout_seconds: float = 4.0
    kb_chunk_target_tokens: int = 650
    kb_chunk_max_tokens: int = 800
    kb_chunk_overlap_tokens: int = 100
    kb_search_top_k: int = 5
    kb_index_max_attempts: int = 5
    lesson_document_max_file_size_bytes: int = 20 * 1024 * 1024
    lesson_document_storage_path: str = "uploads/lesson-documents"

    # Knowledge base: spaces of nested pages and files, edited collaboratively through the collab service.
    kb_file_storage_path: str = "uploads/kb-files"
    kb_file_max_bytes: int = 20 * 1024 * 1024
    kb_content_max_bytes: int = 5 * 1024 * 1024
    # a store of a page opens a new version when the last one is older than this
    kb_version_interval_minutes: int = 10
    kb_tree_max_depth: int = 10
    # Collab service (Hocuspocus): internal URL the API calls for server-side edits, shared secret both ways
    collab_internal_url: str = ""
    collab_internal_secret: str = ""
    collab_request_timeout_seconds: float = 15.0
    # AI edits of a page (assistant scenario kb_edit): synchronous, below a typical 60 s proxy timeout
    ai_kb_edit_timeout_seconds: float = 55.0
    ai_kb_edit_context_chars: int = 40_000

    # Corporate calendar. A range read may span at most this many days (a month grid shows 42).
    calendar_max_range_days: int = 62
    calendar_max_events_per_request: int = 2000
    # IANA zone used when a client does not send one
    calendar_default_timezone: str = "Europe/Moscow"
    calendar_max_meeting_hours: int = 24
    calendar_max_attendees: int = 300
    calendar_free_busy_max_users: int = 50
    # length of a study slot for a lesson that has no duration of its own
    calendar_default_slot_minutes: int = 30
    # how often the worker re-checks that every due assignment has its deadline event
    calendar_deadline_reconcile_seconds: int = 60
    # Product decision still open: may an admin see the details of, edit and cancel internal meetings
    # they do not take part in? false = no special rights, colleagues' meetings are just "busy".
    calendar_admin_manages_meetings: bool = False
    # e-mail reminder this many minutes before an internal meeting starts; 0 turns reminders off
    calendar_reminder_minutes: int = 15
    # domain part of the iCalendar UID of meetings ("<event id>@<domain>"): keep it stable forever
    calendar_ics_domain: str = "edtech.local"

    # Google Calendar (OAuth 2.0 web client from Google Cloud Console). Empty client id = Google is off.
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    # The client page Google returns the user to; must be listed in "Authorized redirect URIs".
    google_redirect_uri: str = "http://localhost:8000/calendar/google/callback"
    # AES-256 key (32 bytes, base64) for Google tokens, separate from AI_SECRETS_KEY; required in production.
    google_tokens_key: str = ""
    google_oauth_state_ttl_seconds: int = 600
    google_http_timeout_seconds: float = 10.0
    # Import window of a connected Google calendar, relative to the moment of the import
    google_import_past_days: int = 30
    google_import_future_days: int = 90
    google_import_page_size: int = 250
    google_sync_max_attempts: int = 5
    # a running import silent for this long is considered dead and is retried
    google_sync_stale_seconds: int = 900
    # safety net for lost push notifications: every idle calendar is synced at least this often
    google_sync_interval_seconds: int = 900
    # opening one's own calendar asks for a sync if the last one is older than this
    google_sync_on_view_seconds: int = 60
    # a calendar whose sync failed is tried again after this pause
    google_sync_error_retry_seconds: int = 3600
    # the import window is re-read in full this often, so that it keeps covering +90 days
    google_full_resync_days: int = 7
    # a Google Meet request without an answer for this long is given up
    google_meet_timeout_seconds: int = 600

    app_version: str = "dev"
    min_client_version: str = ""
    static_dir: str = ""
    https_redirect: bool = False
    hsts_max_age_seconds: int | None = None

    @field_validator("min_client_version", "static_dir", "redis_url", "ai_embedding_model", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("worker_loops", "worker_loops_exclude", mode="before")
    @classmethod
    def _split_names(cls, value: object) -> object:
        if isinstance(value, str):
            return [name.strip() for name in value.split(",") if name.strip()]
        return value

    @model_validator(mode="after")
    def _check_production(self) -> Settings:
        if self.environment == "production" and (
            self.jwt_secret in _INSECURE_SECRETS or len(self.jwt_secret) < 32
        ):
            raise ValueError("JWT_SECRET must be a random string of at least 32 chars in production")
        if self.environment == "production" and self.ai_pii_mode != "mask":
            raise ValueError("AI_PII_MODE=off is allowed only with synthetic data, never in production")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()] or ["*"]

    @property
    def effective_hsts_max_age(self) -> int:
        if self.hsts_max_age_seconds is not None:
            return self.hsts_max_age_seconds
        return 31_536_000 if self.environment == "production" else 0

    @property
    def fernet_key(self) -> bytes:
        return base64.urlsafe_b64encode(hashlib.sha256(self.jwt_secret.encode()).digest())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
