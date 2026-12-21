"""Application settings using pydantic-settings."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, computed_field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def resolve_env_file() -> str | None:
    """UTF-8 env file to load, or None when it is missing or git-crypt locked.

    A locked ``.env`` is binary. Starlette and pydantic both refuse to decode it,
    which took CI down the moment the ciphertext was committed. Secrets then come
    from the process environment, which is what production and CI already use.
    """
    candidate = os.environ.get("KWAMI_ENV_FILE", ".env")
    path = Path(candidate)
    if not path.is_file():
        return None
    try:
        path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    return candidate


def _default_port() -> int:
    """Use PORT (Fly.io, Heroku) or API_PORT or 8080."""
    return int(os.environ.get("PORT") or os.environ.get("API_PORT") or "8080")


def _default_credits_fail_open() -> bool:
    """Fail open outside production unless explicitly configured."""
    value = os.environ.get("CREDITS_FAIL_OPEN_ON_CHECK_ERROR")
    if value is not None:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return os.environ.get("APP_ENV", "development") != "production"


def _default_wallet_enabled() -> bool:
    """Enable wallets by default outside production unless explicitly configured."""
    value = os.environ.get("WALLET_ENABLED")
    if value is not None:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return os.environ.get("APP_ENV", "development") != "production"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        # Tests point KWAMI_ENV_FILE at tests/.env.test so the live .env is never read.
        env_file=resolve_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App
    app_name: str = "kwami-lk-api"
    app_env: Literal["development", "production"] = "development"
    debug: bool = False

    # API Server - must listen on 0.0.0.0 and port from Fly.io (PORT) or API_PORT
    api_host: str = Field(
        default="0.0.0.0",  # noqa: S104 - a container must bind every interface
        alias="API_HOST",
    )
    api_port: int = Field(default_factory=_default_port, alias="API_PORT")

    # CORS - stored as comma-separated string, accessed via property
    # Default "*" for development; set CORS_ORIGINS explicitly in production
    cors_origins_str: str = Field(default="*", alias="CORS_ORIGINS")

    @computed_field
    @property
    def cors_origins(self) -> list[str]:
        """Parse CORS origins from comma-separated string.

        A wildcard in production is refused by ``_production_fails_closed`` rather
        than warned about here, so this stays a pure parse.
        """
        return [origin.strip() for origin in self.cors_origins_str.split(",") if origin.strip()]

    # LiveKit
    livekit_url: str = Field(alias="LIVEKIT_URL")
    livekit_api_key: str = Field(alias="LIVEKIT_API_KEY")
    livekit_api_secret: str = Field(alias="LIVEKIT_API_SECRET")
    livekit_sip_outbound_trunk_id: str | None = Field(
        default=None,
        alias="LIVEKIT_SIP_OUTBOUND_TRUNK_ID",
    )
    livekit_sip_inbound_trunk_id: str | None = Field(
        default=None,
        alias="LIVEKIT_SIP_INBOUND_TRUNK_ID",
    )
    livekit_sip_inbound_uri: str | None = Field(
        default=None,
        alias="LIVEKIT_SIP_INBOUND_URI",
    )
    livekit_sip_dial_transport: str = Field(
        default="tcp",
        alias="LIVEKIT_SIP_DIAL_TRANSPORT",
    )
    livekit_sip_participant_attribute_key: str = Field(
        default="kwami_id",
        alias="LIVEKIT_SIP_PARTICIPANT_ATTRIBUTE_KEY",
    )
    livekit_agent_name: str = Field(
        default="kwami-agent",
        alias="LIVEKIT_AGENT_NAME",
    )
    # Empty dispatches to the agent's production deployment. Naming another one
    # (`lk agent deploy -d <name>`) sends web sessions and phone calls to that
    # build, so it can be tried end to end without promoting it.
    livekit_agent_deployment: str = Field(
        default="",
        alias="LIVEKIT_AGENT_DEPLOYMENT",
    )
    # Tokens are redeemed at connect time, so they do not need a long life. The
    # previous 6 hours meant a leaked token stayed usable for a working day.
    # Raise via env if a client caches tokens across a session.
    livekit_token_ttl_minutes: int = Field(
        default=15,
        ge=1,
        le=360,
        alias="LIVEKIT_TOKEN_TTL_MINUTES",
    )

    # Public URLs / webhooks
    app_public_url: str | None = Field(default=None, alias="APP_PUBLIC_URL")

    # Google account of the user: Gmail and Calendar. Off until all three are set.
    google_oauth_client_id: str | None = Field(default=None, alias="GOOGLE_OAUTH_CLIENT_ID")
    google_oauth_client_secret: str | None = Field(default=None, alias="GOOGLE_OAUTH_CLIENT_SECRET")
    # A Fernet key: encrypts refresh tokens at rest and signs the OAuth state.
    google_token_key: str | None = Field(default=None, alias="GOOGLE_TOKEN_KEY")
    # Where Google sends the browser back, when that is not APP_PUBLIC_URL: a local API
    # keeps the public address for its webhooks, and Google must return to the PC.
    google_redirect_base_url: str | None = Field(default=None, alias="GOOGLE_REDIRECT_BASE_URL")

    # The apps of ours that LinkedIn and Instagram want before anybody can sign in to them.
    # Each is offered once both of its values are set.
    linkedin_client_id: str | None = Field(default=None, alias="LINKEDIN_CLIENT_ID")
    linkedin_client_secret: str | None = Field(default=None, alias="LINKEDIN_CLIENT_SECRET")
    instagram_app_id: str | None = Field(default=None, alias="INSTAGRAM_APP_ID")
    instagram_app_secret: str | None = Field(default=None, alias="INSTAGRAM_APP_SECRET")

    # A Fernet key: encrypts the model keys users connect. The agent holds the same one.
    provider_keys_secret: str | None = Field(default=None, alias="PROVIDER_KEYS_SECRET")

    # Reminders and scheduled reports
    assistant_scheduler_enabled: bool = Field(default=True, alias="ASSISTANT_SCHEDULER_ENABLED")
    assistant_scheduler_interval_seconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        alias="ASSISTANT_SCHEDULER_INTERVAL_SECONDS",
    )

    # Twilio / telephony
    twilio_account_sid: str | None = Field(default=None, alias="TWILIO_ACCOUNT_SID")
    twilio_auth_token: str | None = Field(default=None, alias="TWILIO_AUTH_TOKEN")
    twilio_phone_country: str = Field(default="US", alias="TWILIO_PHONE_COUNTRY")
    twilio_whatsapp_from: str | None = Field(default=None, alias="TWILIO_WHATSAPP_FROM")
    twilio_sip_trunk_sid: str | None = Field(default=None, alias="TWILIO_SIP_TRUNK_SID")
    twilio_voice_status_callback_url: str | None = Field(
        default=None,
        alias="TWILIO_VOICE_STATUS_CALLBACK_URL",
    )
    twilio_messaging_status_callback_url: str | None = Field(
        default=None,
        alias="TWILIO_MESSAGING_STATUS_CALLBACK_URL",
    )

    # SendGrid / email
    sendgrid_api_key: str | None = Field(default=None, alias="SENDGRID_API_KEY")
    sendgrid_inbound_webhook_secret: str | None = Field(
        default=None,
        alias="SENDGRID_INBOUND_WEBHOOK_SECRET",
    )
    email_domain: str = Field(default="kwami.io", alias="EMAIL_DOMAIN")

    # Memory
    zep_api_key: str | None = Field(default=None, alias="ZEP_API_KEY")

    # Supabase
    supabase_url: str | None = Field(default=None, alias="SUPABASE_URL")
    supabase_secret_key: str | None = Field(default=None, alias="SUPABASE_SECRET_KEY")

    # Stripe
    stripe_secret_key: str | None = Field(default=None, alias="STRIPE_SECRET_KEY")
    stripe_webhook_secret: str | None = Field(default=None, alias="STRIPE_WEBHOOK_SECRET")
    stripe_publishable_key: str | None = Field(default=None, alias="STRIPE_PUBLISHABLE_KEY")

    # Wallet / Solana
    wallet_network: str = Field(default="mainnet-beta", alias="WALLET_NETWORK")
    wallet_enabled: bool = Field(
        default_factory=_default_wallet_enabled,
        alias="WALLET_ENABLED",
    )
    wallet_custody_provider: str = Field(default="mock", alias="WALLET_CUSTODY_PROVIDER")
    wallet_custody_signing_secret: str | None = Field(
        default=None,
        alias="WALLET_CUSTODY_SIGNING_SECRET",
    )
    wallet_webhook_secret: str | None = Field(default=None, alias="WALLET_WEBHOOK_SECRET")
    wallet_card_provider_base_url: str = Field(
        default="https://buy-provider.example.com",
        alias="WALLET_CARD_PROVIDER_BASE_URL",
    )

    # Kwami API key (shared secret between agent and API for usage reporting)
    kwami_api_key: str | None = Field(default=None, alias="KWAMI_API_KEY")

    # Admin access for reconciliation and other internal operations
    admin_api_key: str | None = Field(default=None, alias="ADMIN_API_KEY")
    admin_emails_str: str = Field(default="", alias="ADMIN_EMAILS")

    # Credits / billing safety
    credits_fail_open_on_check_error: bool = Field(
        default_factory=_default_credits_fail_open,
        alias="CREDITS_FAIL_OPEN_ON_CHECK_ERROR",
    )

    # Billing policy
    billing_pricing_version: str = Field(
        default="2026-11-02",
        alias="BILLING_PRICING_VERSION",
    )
    billing_markup_multiplier: float = Field(
        default=1.75,
        alias="BILLING_MARKUP_MULTIPLIER",
    )
    billing_fixed_fee_usd: float = Field(
        default=0.0,
        alias="BILLING_FIXED_FEE_USD",
    )
    billing_fallback_cost_per_1m_tokens_usd: float = Field(
        default=2.0,
        alias="BILLING_FALLBACK_COST_PER_1M_TOKENS_USD",
    )
    # Models the catalog does not know yet. Priced at the dearest of their kind, so a new
    # model is never served for free; the row is marked `fallback` so it gets noticed.
    billing_fallback_stt_per_minute_usd: float = Field(
        default=0.0092,
        alias="BILLING_FALLBACK_STT_PER_MINUTE_USD",
    )
    billing_fallback_tts_per_1m_characters_usd: float = Field(
        default=80.0,
        alias="BILLING_FALLBACK_TTS_PER_1M_CHARACTERS_USD",
    )
    billing_fallback_realtime_per_minute_usd: float = Field(
        default=0.10,
        alias="BILLING_FALLBACK_REALTIME_PER_MINUTE_USD",
    )
    billing_browser_per_minute_usd: float = Field(
        default=0.005,
        alias="BILLING_BROWSER_PER_MINUTE_USD",
    )

    # Someone on their own model keys pays the providers directly and us for the
    # platform: a fee per day of use that covers these minutes, then per extra minute.
    # 600 is about $18 for 30 days of use. The floor is what LiveKit costs us per minute.
    billing_platform_day_credits: int = Field(
        default=600,
        alias="BILLING_PLATFORM_DAY_CREDITS",
    )
    billing_platform_day_minutes: float = Field(
        default=30.0,
        alias="BILLING_PLATFORM_DAY_MINUTES",
    )
    billing_platform_extra_minute_credits: int = Field(
        default=20,
        alias="BILLING_PLATFORM_EXTRA_MINUTE_CREDITS",
    )
    billing_infra_per_minute_usd: float = Field(
        default=0.01,
        alias="BILLING_INFRA_PER_MINUTE_USD",
    )

    # External service costs are plan-dependent, so keep them configurable.
    billing_tavily_search_per_call_usd: float = Field(
        default=0.008,
        alias="BILLING_TAVILY_SEARCH_PER_CALL_USD",
    )
    billing_tavily_extract_per_call_usd: float = Field(
        default=0.008,
        alias="BILLING_TAVILY_EXTRACT_PER_CALL_USD",
    )
    billing_serpapi_search_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_SERPAPI_SEARCH_PER_CALL_USD",
    )
    billing_microlink_fetch_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_MICROLINK_FETCH_PER_CALL_USD",
    )
    billing_zep_add_messages_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_ADD_MESSAGES_PER_CALL_USD",
    )
    billing_zep_get_context_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_GET_CONTEXT_PER_CALL_USD",
    )
    billing_zep_search_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_SEARCH_PER_CALL_USD",
    )
    billing_zep_get_user_name_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_GET_USER_NAME_PER_CALL_USD",
    )
    billing_zep_create_user_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_CREATE_USER_PER_CALL_USD",
    )
    billing_zep_create_thread_per_call_usd: float = Field(
        default=0.0,
        alias="BILLING_ZEP_CREATE_THREAD_PER_CALL_USD",
    )

    # Provider reconciliation credentials and pricing inputs
    openai_admin_key: str | None = Field(default=None, alias="OPENAI_ADMIN_KEY")
    openai_api_base: str = Field(
        default="https://api.openai.com/v1",
        alias="OPENAI_API_BASE",
    )
    tavily_api_key: str | None = Field(default=None, alias="TAVILY_API_KEY")
    #: Lists the account's own ElevenLabs voices for the voice picker (the
    #: agent reads the same key under either spelling).
    elevenlabs_api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("ELEVEN_API_KEY", "ELEVENLABS_API_KEY")
    )
    #: Speak a sample of an OpenAI or Gemini voice for the picker. Without them, the
    #: key the user connected is used, and without that there is no sample.
    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")
    google_api_key: str | None = Field(default=None, alias="GOOGLE_API_KEY")
    tavily_project_id: str | None = Field(default=None, alias="TAVILY_PROJECT_ID")
    reconciliation_tavily_cost_per_credit_usd: float = Field(
        default=0.008,
        alias="RECONCILIATION_TAVILY_COST_PER_CREDIT_USD",
    )
    livekit_cloud_project_id: str | None = Field(
        default=None,
        alias="LIVEKIT_CLOUD_PROJECT_ID",
    )
    livekit_cloud_api_base: str = Field(
        default="https://cloud-api.livekit.io/api",
        alias="LIVEKIT_CLOUD_API_BASE",
    )
    livekit_analytics_token: str | None = Field(
        default=None,
        alias="LIVEKIT_ANALYTICS_TOKEN",
    )
    reconciliation_livekit_connection_minute_usd: float = Field(
        default=0.0,
        alias="RECONCILIATION_LIVEKIT_CONNECTION_MINUTE_USD",
    )
    reconciliation_livekit_bandwidth_gb_usd: float = Field(
        default=0.0,
        alias="RECONCILIATION_LIVEKIT_BANDWIDTH_GB_USD",
    )
    zep_api_base: str = Field(
        default="https://api.getzep.com/api/v2",
        alias="ZEP_API_BASE",
    )
    zep_usage_api_url: str | None = Field(default=None, alias="ZEP_USAGE_API_URL")

    # Rate limiting
    #
    # In-process by default, so limits are per worker. A `redis://` URI makes them
    # exact across machines; see src/api/ratelimit.py for why the approximate
    # version is still the right shape for abuse control.
    rate_limit_enabled: bool = Field(default=True, alias="RATE_LIMIT_ENABLED")
    rate_limit_storage_uri: str = Field(default="memory://", alias="RATE_LIMIT_STORAGE_URI")

    # Largest request body accepted, in bytes. Inbound email carries attachments.
    max_request_body_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1024,
        alias="MAX_REQUEST_BODY_BYTES",
    )

    # JSON logs in production, human-readable lines on a laptop.
    log_json: bool = Field(default=True, alias="LOG_JSON")

    # uvicorn worker processes. One per core is the usual starting point; the Fly
    # VM is sized to match in fly.toml. `WEB_CONCURRENCY` is the conventional name
    # and is what Fly and Heroku set.
    web_concurrency: int = Field(default=2, ge=1, le=32, alias="WEB_CONCURRENCY")

    # Enable OpenAPI docs (/docs, /redoc) in production when set to true
    enable_docs: bool = Field(default=False, alias="ENABLE_DOCS")

    @model_validator(mode="after")
    def _production_fails_closed(self) -> Settings:
        """Refuse to boot a production process that is missing a secret it needs.

        ``docs/security.md`` has always claimed "the process refuses to start when a
        required variable is missing". It did not: only the three ``LIVEKIT_*`` fields
        have no default, so production booted happily with no Supabase key, no Stripe
        webhook secret and no inbound-webhook secrets -- and then either 500ed on every
        request or, worse, accepted unsigned webhooks.

        Every rule below is conditional on the feature actually being switched on, so
        turning a feature off stays a supported deployment rather than a boot failure.
        A misconfiguration that fails at boot is a rollback; the same one discovered at
        request time is an incident.
        """
        if self.app_env != "production":
            return self

        problems: list[str] = []

        # Starlette echoes the caller's Origin when allow_origins is "*" and
        # allow_credentials is True -- which src.main sets. That is not the
        # "browser-incompatible combination" it was once documented as; it is an
        # open credentialed CORS policy that any origin passes.
        if "*" in self.cors_origins:
            problems.append(
                "CORS_ORIGINS is '*'. With allow_credentials=True this echoes any "
                "caller's Origin. Set explicit origins."
            )

        if not self.supabase_url:
            problems.append("SUPABASE_URL is required (JWT verification and every DB read).")
        if not self.supabase_secret_key:
            problems.append("SUPABASE_SECRET_KEY is required (credits ledger and all writes).")
        if not self.kwami_api_key:
            problems.append("KWAMI_API_KEY is required (agent usage reporting answers 503).")

        # Either mechanism is a complete admin identity; requiring both would refuse a
        # deployment that has deliberately picked one.
        if not self.admin_api_key and not self.admin_emails:
            problems.append("ADMIN_API_KEY or ADMIN_EMAILS is required to reach /admin/*.")

        if self.stripe_secret_key and not self.stripe_webhook_secret:
            problems.append(
                "STRIPE_WEBHOOK_SECRET is required when STRIPE_SECRET_KEY is set; "
                "without it a forged webhook can grant credits."
            )
        if self.sendgrid_api_key and not self.sendgrid_inbound_webhook_secret:
            problems.append(
                "SENDGRID_INBOUND_WEBHOOK_SECRET is required when SENDGRID_API_KEY is set; "
                "without it /webhooks/email/inbound accepts forged mail."
            )
        if self.twilio_account_sid and not self.twilio_auth_token:
            problems.append(
                "TWILIO_AUTH_TOKEN is required when TWILIO_ACCOUNT_SID is set; "
                "it is what signs and verifies the inbound webhooks."
            )
        # Twilio signs the URL configured on the number, which is derived from this.
        # See the reasoning in src.services.twilio_service.signed_url_candidates:
        # without it, validation falls back to request-derived URLs.
        if self.twilio_account_sid and not self.app_public_url:
            problems.append(
                "APP_PUBLIC_URL is required when Twilio is configured; it is the URL "
                "Twilio signs, and the only candidate that request headers cannot influence."
            )

        # The mock provider returns `mock_<sha256>` strings. They are not Solana
        # addresses: anything sent to one is unrecoverable.
        if self.wallet_enabled and self.wallet_custody_provider == "mock":
            problems.append(
                "WALLET_CUSTODY_PROVIDER is 'mock' while WALLET_ENABLED is true. "
                "The mock provider mints addresses that cannot receive funds."
            )
        if (
            self.wallet_enabled
            and self.wallet_custody_provider != "mock"
            and not self.wallet_custody_signing_secret
        ):
            problems.append(
                "WALLET_CUSTODY_SIGNING_SECRET is required for a non-mock custody provider."
            )

        if problems:
            raise ValueError("Refusing to start in production:\n  - " + "\n  - ".join(problems))
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def show_docs(self) -> bool:
        """Whether to expose the API docs: /docs, /swagger, /redoc and /openapi.json."""
        return not self.is_production or self.enable_docs

    @property
    def auth_enabled(self) -> bool:
        """Check if authentication is configured."""
        return self.supabase_url is not None

    @property
    def google_enabled(self) -> bool:
        return bool(
            self.google_oauth_client_id
            and self.google_oauth_client_secret
            and self.google_token_key
            and self.app_public_url
        )

    @property
    def twilio_enabled(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token)

    @property
    def telephony_enabled(self) -> bool:
        return self.twilio_enabled and bool(self.livekit_sip_outbound_trunk_id)

    @property
    def email_enabled(self) -> bool:
        return bool(self.sendgrid_api_key)

    @computed_field
    @property
    def admin_emails(self) -> list[str]:
        """Parse admin emails from a comma-separated string."""
        return [
            email.strip().lower() for email in self.admin_emails_str.split(",") if email.strip()
        ]

    @computed_field
    @property
    def supabase_jwks_url(self) -> str | None:
        """Get JWKS URL for Supabase project."""
        if self.supabase_url:
            return f"{self.supabase_url}/auth/v1/.well-known/jwks.json"
        return None

    @computed_field
    @property
    def supabase_issuer(self) -> str | None:
        """The ``iss`` claim Supabase puts in its access tokens.

        Passed to ``jwt.decode`` in ``src.core.security``. ``None`` when Supabase is
        not configured, which PyJWT treats as "do not check" -- and which cannot be
        reached anyway, because the JWKS client is ``None`` on the same condition.
        """
        if self.supabase_url:
            return f"{self.supabase_url}/auth/v1"
        return None


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


settings = get_settings()
