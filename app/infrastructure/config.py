"""Application configuration via environment variables."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


AiCapability = Literal["text", "documents", "images"]


class Settings(BaseSettings):
    """All runtime configuration. Secrets must come from env, never defaults."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_name: str = "B2B EdTech Backend"
    environment: Literal["local", "test", "production"] = "local"
    debug: bool = False
    api_prefix: str = "/api/v1"
    # Annotated with NoDecode: pydantic-settings must not try to JSON-parse
    # the raw env string before our comma-splitting validator runs.
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["*"])

    # Web client delivery (PWA / offline mode, docs/AGENTS.md §22)
    # Release id of this deployment; sent as X-App-Version and by GET /version.
    app_version: str = "dev"
    # Oldest web-client build the API still supports (dotted numbers, e.g. "1.4.0").
    # Requests whose X-Client-Version is lower get 426. Empty = no enforcement.
    min_client_version: str = ""
    # Directory with the built frontend (index.html, sw.js, manifest, assets/).
    # Empty = API only.
    static_dir: str = ""
    # Redirect plain-HTTP requests (as seen by the app, i.e. after uvicorn's
    # proxy-header handling) to HTTPS.
    https_redirect: bool = False
    # Strict-Transport-Security max-age on HTTPS responses; None = one year in
    # production, off elsewhere; 0 = off.
    hsts_max_age_seconds: int | None = None

    # PostgreSQL
    database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://edtech:edtech@localhost:5432/edtech")
    )
    db_echo: bool = False
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # Redis (rate limiting, cache)
    redis_url: RedisDsn = Field(default=RedisDsn("redis://localhost:6379/0"))

    # JWT
    jwt_secret: SecretStr = Field(default=SecretStr("dev-only-secret-change-me"))
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 14

    # Kafka
    kafka_bootstrap_servers: str = "localhost:9092"
    kafka_outbox_poll_interval: float = 1.0
    kafka_outbox_batch_size: int = 100
    kafka_topic_domain_events: str = "edtech.domain.events"
    kafka_topic_notifications: str = "edtech.notifications"
    kafka_topic_dlq: str = "edtech.domain.dlq"

    # ClickHouse (native protocol port)
    clickhouse_host: str = "localhost"
    clickhouse_port: int = 9000
    clickhouse_user: str = "default"
    clickhouse_password: SecretStr = Field(default=SecretStr(""))
    clickhouse_database: str = "edtech_analytics"
    clickhouse_batch_interval: float = 5.0
    clickhouse_batch_size: int = 500

    # SMTP
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: SecretStr = Field(default=SecretStr(""))
    smtp_use_tls: bool = False
    smtp_sender_email: str = "no-reply@edtech.local"
    smtp_sender_name: str = "EdTech LMS"

    # Onboarding tokens
    onboarding_token_ttl_hours: int = 72

    # Base URL used in outbound emails (activation links etc.)
    public_base_url: str = "http://localhost:8000"

    # CSV import
    csv_max_file_size_bytes: int = 5 * 1024 * 1024  # 5 MB
    csv_max_rows: int = 10_000
    csv_auto_create_departments: bool = True

    # Lesson images
    lesson_image_max_file_size_bytes: int = 5 * 1024 * 1024
    lesson_image_storage_path: str = "uploads/lesson-images"

    # Department tree
    departments_max_depth: int = 10
    departments_max_per_org: int = 500

    # AI agent (OpenAI-compatible API via A6API)
    ai_api_key: SecretStr = Field(default=SecretStr(""))
    ai_base_url: str = "https://api.a6api.com/v1"
    ai_model: str = "gpt-6-luna"  # default model
    # Models a client may choose from (comma-separated in env). The default
    # model is always included.
    ai_available_models: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["gpt-6-luna", "glm-5.3"]
    )
    # What each model accepts as input: any of "text", "documents", "images"
    # ("text" is always implied). JSON in env, e.g.
    # AI_MODEL_CAPABILITIES='{"glm-5.3": ["text", "documents"]}' — an env value
    # replaces this whole map. Models missing from it accept text only.
    ai_model_capabilities: dict[str, list[AiCapability]] = Field(
        default_factory=lambda: {
            "gpt-6-luna": ["text", "documents", "images"],
            "glm-5.3": ["text", "documents"],
        }
    )
    # Attachments sent to the agent (multipart POST /ai/execute)
    ai_attachments_max_files: int = 5
    ai_attachment_max_file_size_bytes: int = 10 * 1024 * 1024
    ai_attachment_max_text_chars: int = 50_000  # extracted text kept per document
    ai_max_turns: int = 20
    ai_max_tokens: int = 4096
    ai_temperature: float = 0.4
    ai_request_timeout: int = 120  # per-LLM-call timeout (seconds)
    # Assistant scenarios (see docs/AGENTS.md §21)
    ai_lesson_context_max_chars: int = 20_000  # lesson text sent to the model
    ai_history_turns: int = 6  # previous exchanges replayed in a conversation
    ai_analytics_max_rows: int = 30  # lessons / laggards listed in the summary
    ai_learner_max_turns: int = 6  # tool-call turns for employee scenarios

    # Rate limiting (auth endpoints), attempts per window
    rate_limit_attempts: int = 10
    rate_limit_window_seconds: int = 60

    # Pagination
    default_page_size: int = 20
    max_page_size: int = 100

    # Background workers
    worker_poll_interval: float = 2.0
    email_max_retries: int = 3
    email_retry_backoff_seconds: float = 30.0

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_cors(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @field_validator("ai_available_models", mode="before")
    @classmethod
    def _split_ai_models(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [m.strip() for m in v.split(",") if m.strip()]
        return v

    @model_validator(mode="after")
    def _ensure_default_ai_model_available(self) -> "Settings":
        if self.ai_model not in self.ai_available_models:
            self.ai_available_models = [self.ai_model, *self.ai_available_models]
        return self

    @model_validator(mode="after")
    def _check_production_secrets(self) -> "Settings":
        if self.environment == "production":
            if self.jwt_secret.get_secret_value() == "dev-only-secret-change-me":
                raise ValueError(
                    "JWT_SECRET must be set to a real secret in production"
                )
        return self

    def ai_capabilities_for(self, model: str) -> list[AiCapability]:
        """Input kinds ``model`` accepts; ``text`` is always included."""
        caps = self.ai_model_capabilities.get(model, [])
        return ["text", *[c for c in dict.fromkeys(caps) if c != "text"]]

    @property
    def hsts_seconds(self) -> int:
        if self.hsts_max_age_seconds is not None:
            return self.hsts_max_age_seconds
        return 31_536_000 if self.environment == "production" else 0

    @property
    def database_url_sync(self) -> str:
        """URL for Alembic (sync driver)."""
        return str(self.database_url).replace("+asyncpg", "+psycopg2")

    @property
    def jwt_secret_str(self) -> str:
        return self.jwt_secret.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    return Settings()
