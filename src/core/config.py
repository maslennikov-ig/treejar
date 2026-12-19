from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.llm.model_capabilities import is_known_model_id, validate_openrouter_model_id

logger = logging.getLogger(__name__)

DEFAULT_VOICE_TRANSCRIPTION_MODEL = "openai/gpt-4o-mini-transcribe"
_LEGACY_VOICE_CHAT_MODEL = "mistralai/voxtral-small-24b-2507"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_name: str = "treejar-ai-bot"
    app_env: str = "development"
    app_debug: bool = False
    # Swagger/ReDoc/OpenAPI routes expose the full API map; opt-in only.
    app_docs_enabled: bool = False
    app_log_level: str = "INFO"
    app_secret_key: str = "change-me-in-production"
    # Emergency recovery gate: app accepts only Wazzup inbound and the worker
    # registers only process_incoming_batch, with no cron or embedding warmup.
    test_channel_restore_mode: bool = False

    # Database (Supabase Cloud)
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/treejar"
    database_url_direct: str | None = None  # For migrations (bypasses pooler)

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # OpenRouter (LLM)
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model_fast: str = "openai/gpt-6-luna"
    # Repository fallback for the customer-facing model. A present
    # `system_configs.openrouter_model_main` value overrides it for DB-backed
    # turns; a missing or failed lookup uses this value. It does not claim what
    # value a deployed database currently holds.
    openrouter_model_main: str = "openai/gpt-6-luna"
    llm_non_core_budget_blocked: bool = False
    # Reads customer photos and documents into text before the sales turn.
    # Must accept image and file input on OpenRouter; empty disables reading.
    # Chosen 2026-11-07 on a 7-model bake-off of real cases (chair photo,
    # catalog screenshots, BOQ scan): most careful reading at the cheapest
    # tier, ~3.5s and ~USD0.0004 per image (tj-loge.1).
    media_description_model: str = "anthropic/claude-haiku-5.5"
    voice_transcription_model: str = Field(
        default=DEFAULT_VOICE_TRANSCRIPTION_MODEL,
        validation_alias=AliasChoices(
            "VOICE_TRANSCRIPTION_MODEL",
            "VOXTRAL_MODEL",
        ),
    )

    # Customer facts memory rollout
    customer_facts_mode: str = "disabled"
    customer_facts_max_context_orders: int = 3

    # Prose guard policy ("trust_model" | "legacy" | "auto")
    prose_guards_mode: str = "auto"

    # Privacy controls
    pii_masking_enabled: bool = False

    # Wazzup (WhatsApp Gateway)
    wazzup_api_key: str = ""
    wazzup_api_url: str = "https://api.wazzup24.com/v3"
    wazzup_channel_id: str = ""  # UUID of the WhatsApp channel in Wazzup
    # Independent outbound allow decision. Empty means no customer sends.
    wazzup_outbound_allowed_channel_id: str = ""
    wazzup_allowed_ips: str = (
        ""  # Comma-separated CIDRs, e.g. "94.242.232.0/22,172.241.70.0/22"
    )
    # Comma-separated CIDRs/IPs whose unauthenticated mirror webhooks are stored
    # strictly in observe-only shadow_webhook_events (zero bot/queue/CRM work).
    wazzup_shadow_audit_ips: str = "46.225.136.202"
    wazzup_webhook_auth_mode: Literal["disabled", "observe", "enforce"] = "disabled"
    wazzup_webhook_secret: SecretStr = SecretStr("")
    # Shared-account callback ownership requires explicit operator activation.
    wazzup_webhook_guard_enabled: bool = False
    # A customer often sends one thought as several WhatsApp messages. Noor
    # answers once the chat has been quiet this long, but never waits longer
    # than the cap after the oldest unanswered message. 0 disables the wait.
    inbound_quiet_seconds: float = 15.0
    inbound_quiet_max_wait_seconds: float = 60.0

    # Zoho CRM
    zoho_crm_client_id: str = ""
    zoho_crm_client_secret: str = ""
    zoho_crm_refresh_token: str = ""
    zoho_crm_api_url: str = "https://www.zohoapis.eu/crm/v7"
    zoho_crm_accounts_url: str = "https://accounts.zoho.eu"

    # Zoho Inventory
    zoho_inventory_client_id: str = ""
    zoho_inventory_client_secret: str = ""
    zoho_inventory_refresh_token: str = ""
    zoho_inventory_api_url: str = "https://www.zohoapis.eu/inventory/v1"
    zoho_inventory_org_id: str = ""
    # Activation requires owner-approved provider evidence, never a mock result.
    zoho_stock_incremental_enabled: bool = False
    zoho_stock_coverage_evidence: str = ""
    zoho_stock_overlap_seconds: int = Field(default=120, ge=1, le=3600)
    zoho_stock_daily_hour_utc: int = Field(default=3, ge=0, le=23)
    zoho_stock_daily_minute_utc: int = Field(default=17, ge=0, le=59)
    # 0 uses direct selected-ID reads until a bounded account probe verifies bulk.
    zoho_stock_bulk_size: int = Field(default=0, ge=0, le=200)
    zoho_stock_bulk_evidence: str = ""

    # Catalog source of truth
    catalog_source_name: str = "treejar_catalog_api"
    catalog_api_url: str = "https://new.treejartrading.ae/api/catalog"
    catalog_api_timeout_seconds: float = 20.0
    catalog_api_max_retries: int = 3
    catalog_api_page_size: int = 100

    # Embeddings
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimension: int = 1024

    # Admin Panel
    admin_username: str = "admin"
    admin_password: str = "change-me-admin-password"

    # Telegram Notifications (Stage 2)
    telegram_bot_token: str = ""
    telegram_bot_username: str = "Treejar_Trading_bot"
    telegram_chat_id: str = ""
    telegram_allowed_inbound_phone: str = "+971551220665"
    telegram_admin_user_ids: str = ""
    telegram_admin_login_ttl_seconds: int = 300

    # Privacy-safe runtime monitoring (external alerts remain opt-in)
    runtime_monitoring_enabled: bool = False
    runtime_monitoring_telegram_enabled: bool = False
    runtime_monitoring_alert_cooldown_seconds: int = Field(default=1800, ge=1)
    inbound_batch_quarantine_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60,
    )
    runtime_monitoring_maintenance_status_path: str = Field(
        default="/opt/noor/logs/maintenance/docker-maintenance.status",
        min_length=1,
    )

    # API key for internal endpoints (referrals, reports, notifications)
    api_key: str = ""

    # Treejar Hub (hub.starec.ai) agent adapter — see services/hub_agent.py.
    # hub_agent_token: the key Hub sends to Noor; hub_api_key: the key Noor
    # sends to Hub. Off unless enabled and both keys are set.
    hub_agent_enabled: bool = False
    hub_agent_token: str = ""
    hub_api_key: str = ""
    hub_api_url: str = "https://hub.starec.ai"

    # Domain (optional, for HTTPS)
    domain: str = ""

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def migration_database_url(self) -> str:
        """URL for Alembic migrations (direct connection, no pooler)."""
        return self.database_url_direct or self.database_url

    @field_validator("voice_transcription_model")
    @classmethod
    def migrate_legacy_voice_chat_model(cls, value: str) -> str:
        if isinstance(value, str) and value.strip() == _LEGACY_VOICE_CHAT_MODEL:
            logger.warning(
                "VOXTRAL_MODEL selects a chat-era model; using the dedicated "
                "STT default instead"
            )
            return DEFAULT_VOICE_TRANSCRIPTION_MODEL
        return value

    @field_validator(
        "openrouter_model_main",
        "openrouter_model_fast",
        "media_description_model",
        "voice_transcription_model",
    )
    @classmethod
    def validate_openrouter_models(cls, value: str, info: ValidationInfo) -> str:
        field_name = info.field_name or "model"
        validated = validate_openrouter_model_id(
            value,
            allow_empty=(field_name == "media_description_model"),
        )
        if validated and not is_known_model_id(validated):
            logger.warning(
                "Unrecognized OpenRouter model ID for %s: %s",
                field_name,
                validated,
            )
        return validated

    @model_validator(mode="after")
    def validate_production_secrets(self) -> Settings:
        webhook_secret = self.wazzup_webhook_secret.get_secret_value()
        if self.wazzup_webhook_auth_mode in {"observe", "enforce"} and (
            len(webhook_secret.encode("utf-8")) < 32
            or any(character.isspace() for character in webhook_secret)
        ):
            raise ValueError(
                "wazzup_webhook_secret must be at least 32 UTF-8 bytes "
                "without whitespace when webhook auth is observe or enforce"
            )
        if self.is_production:
            if self.app_secret_key == "change-me-in-production":
                raise ValueError("app_secret_key must be changed in production")
            if self.admin_password == "change-me-admin-password":
                raise ValueError("admin_password must be changed in production")
            if not self.api_key:
                raise ValueError("api_key must be set in production")
        return self


settings = Settings()


async def get_system_config(db: Any, key: str, default: str) -> str:
    """Fetch a configuration value from the DB, fallback to default."""
    from sqlalchemy import select

    from src.models.system_config import SystemConfig

    try:
        stmt = select(SystemConfig).where(SystemConfig.key == key)
        result = await db.execute(stmt)
        config = result.scalar_one_or_none()

        if config:
            return str(config.value)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to fetch system config '%s', using default", key
        )

    return default


_UNPATCHED_GET_SYSTEM_CONFIG = get_system_config


async def get_system_configs(
    db: Any,
    defaults: Mapping[str, str],
) -> dict[str, str]:
    """Fetch multiple configuration values in one query, fallback to defaults."""
    resolved = {key: str(default) for key, default in defaults.items()}
    if not resolved:
        return resolved

    from sqlalchemy import select

    from src.models.system_config import SystemConfig

    try:
        stmt = select(SystemConfig).where(SystemConfig.key.in_(tuple(resolved)))
        result = await db.execute(stmt)
        for config in result.scalars().all():
            if config.key in resolved:
                resolved[str(config.key)] = str(config.value)
    except Exception:
        logger.warning(
            "Failed to fetch system configs %s, using defaults",
            tuple(resolved),
        )

    return resolved
