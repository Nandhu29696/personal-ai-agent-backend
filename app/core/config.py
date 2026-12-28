from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# The repository root (this backend folder); .env lives here.
ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """All configuration comes from environment variables or the .env in this repository."""

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "test", "staging", "production"] = "local"

    # PostgreSQL: DB_* is preferred; POSTGRES_* remains supported for existing deployments.
    db_type: Literal["postgresql"] = "postgresql"
    postgres_db: str = Field(
        default="personal_ai_agent",
        validation_alias=AliasChoices("DB_NAME", "POSTGRES_DB", "postgres_db"),
    )
    postgres_user: str = Field(
        default="postgres",
        validation_alias=AliasChoices("DB_USER", "POSTGRES_USER", "postgres_user"),
    )
    postgres_password: str = Field(
        default="",
        validation_alias=AliasChoices("DB_PASSWORD", "POSTGRES_PASSWORD", "postgres_password"),
    )
    postgres_host: str = Field(
        default="localhost",
        validation_alias=AliasChoices("DB_HOST", "POSTGRES_HOST", "postgres_host"),
    )
    postgres_port: int = Field(
        default=5432,
        validation_alias=AliasChoices("DB_PORT", "POSTGRES_PORT", "postgres_port"),
    )
    # Tests drop every table in this database, so it must differ from POSTGRES_DB.
    postgres_test_db: str = "personal_ai_agent_test"
    database_url: str = ""
    migration_database_url: str | None = None
    test_database_url: str | None = None

    def _postgres_url(self, database: str) -> str:
        # asyncpg tries IPv6 first for "localhost", which is slow on Windows; use IPv4.
        host = "127.0.0.1" if self.postgres_host == "localhost" else self.postgres_host
        auth = quote(self.postgres_user, safe="")
        if self.postgres_password:
            auth += ":" + quote(self.postgres_password, safe="")
        return f"postgresql+asyncpg://{auth}@{host}:{self.postgres_port}/{quote(database, safe='')}"

    @model_validator(mode="after")
    def _database_urls(self) -> "Settings":
        if not self.database_url:
            self.database_url = self._postgres_url(self.postgres_db)
        if self.test_database_url is None and self.postgres_test_db != self.postgres_db:
            self.test_database_url = self._postgres_url(self.postgres_test_db)
        if self.test_database_url and self.test_database_url == self.database_url:
            self.test_database_url = None  # never let the test suite wipe the app database
        return self

    google_web_client_id: str = ""
    google_web_client_secret: str = ""

    jwt_signing_key: str = Field(default="change_me_to_a_long_random_value", min_length=16)
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    # Web app: refresh token in an httpOnly cookie (app/auth/web_cookie.py).
    refresh_cookie_name: str = "paa_refresh"
    # Leave empty for a host-only cookie. Set e.g. ".example.com" only if the API and the
    # website are on different subdomains AND the cookie must be shared between them.
    refresh_cookie_domain: str = ""
    # None: Secure in staging/production, plain on a local http:// machine.
    refresh_cookie_secure: bool | None = None
    # A password sign-in on a device not seen before waits for a link (or code) sent by email.
    login_confirm_enabled: bool = True
    trusted_device_days: int = Field(30, ge=1, le=365)
    # A new password account can't sign in until the emailed code is entered. Turn off only
    # for a local setup with no mail server.
    email_verification_required: bool = True
    # Everyone must sign in with an authenticator-app code too (admin can change it in the app;
    # a per-user switch overrides it). 0 off, 1 on.
    mfa_required: int = Field(0, ge=0, le=1)
    # The website's address, for links in emails (the sign-in confirmation link).
    web_base_url: str = "http://localhost:8081"

    cors_allowed_origins: Annotated[list[str], NoDecode] = []
    auth_dev_login_enabled: bool = False

    # Security: per-IP limits on sign-in and code endpoints. Trust X-Forwarded-For only
    # when the API runs behind your own reverse proxy that sets it.
    rate_limit_enabled: bool = True
    trust_proxy_headers: bool = False

    # Approvals
    approval_ttl_hours: int = 72

    # Google integrations (Calendar now, Gmail in Phase 2). Uses the Web OAuth client.
    google_integration_redirect_uri: str = (
        "http://localhost:8000/api/v1/integrations/google/callback"
    )
    # Outlook mail (Microsoft Graph). An app registration in Microsoft Entra; "common" takes
    # personal Microsoft accounts and work or school ones.
    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_tenant: str = "common"
    microsoft_integration_redirect_uri: str = (
        "http://localhost:8000/api/v1/integrations/microsoft/callback"
    )
    # base64 (url-safe) of 32 random bytes; encrypts stored Google and Microsoft tokens
    token_encryption_key: str = ""
    # Where the OAuth callback may send the browser back to (the app's deep links).
    integration_return_prefixes: Annotated[list[str], NoDecode] = ["personalaiagent://"]

    # Verified emails (Google sign-in) that get the admin role automatically. Comma separated.
    admin_emails: Annotated[list[str], NoDecode] = []

    @field_validator("admin_emails", mode="before")
    @classmethod
    def _split_admins(cls, value: object) -> object:
        if isinstance(value, str):
            return [e.strip().lower() for e in value.split(",") if e.strip()]
        return [str(e).lower() for e in value] if isinstance(value, list) else value

    @field_validator("integration_return_prefixes", mode="before")
    @classmethod
    def _split_prefixes(cls, value: object) -> object:
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        return value

    @property
    def allowed_return_prefixes(self) -> list[str]:
        # Expo Go deep links (exp://…) are only accepted on a developer machine.
        return self.integration_return_prefixes + (["exp://"] if self.app_env == "local" else [])

    # Notification Agent — email channel (local: Mailpit on 1025, inbox UI on 8025).
    # Each also accepts the Django-style name (EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, ...).
    smtp_host: str = Field("127.0.0.1", validation_alias=AliasChoices("SMTP_HOST", "EMAIL_HOST"))
    smtp_port: int = Field(1025, validation_alias=AliasChoices("SMTP_PORT", "EMAIL_PORT"))
    smtp_username: str = Field(
        "", validation_alias=AliasChoices("SMTP_USERNAME", "EMAIL_HOST_USER"))
    smtp_password: str = Field(
        "", validation_alias=AliasChoices("SMTP_PASSWORD", "EMAIL_HOST_PASSWORD"))
    smtp_starttls: bool = Field(
        False, validation_alias=AliasChoices("SMTP_STARTTLS", "EMAIL_USE_TLS"))
    smtp_ssl: bool = Field(False, validation_alias=AliasChoices("SMTP_SSL", "EMAIL_USE_SSL"))
    smtp_timeout: float = Field(20, validation_alias=AliasChoices("SMTP_TIMEOUT", "EMAIL_TIMEOUT"))
    smtp_from: str = Field("Personal AI Agent <no-reply@personal-ai-agent.local>",
                           validation_alias=AliasChoices("SMTP_FROM", "DEFAULT_FROM_EMAIL"))

    @field_validator("smtp_password", mode="after")
    @classmethod
    def _strip_app_password_spaces(cls, value: str) -> str:
        # Gmail shows app passwords as four groups of four; the spaces aren't part of it.
        return value.replace(" ", "")

    @field_validator("smtp_from", mode="after")
    @classmethod
    def _sender_name(cls, value: str) -> str:
        # A bare address gets the app's name, so mail shows "Personal AI Agent" as the sender.
        value = value.strip()
        return value if "<" in value or not value else f"Personal AI Agent <{value}>"

    # Notification Agent — web push (browser notifications). Generate a key pair once per server;
    # the public key goes to browsers, the private key signs each push. Empty = web push off.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:push@personal-ai-agent.app"

    # Notification Agent — push channel (Expo push service, delivers via FCM / APNs)
    expo_push_url: str = "https://exp.host/--/api/v2/push/send"
    expo_access_token: str = ""

    # Background worker
    worker_poll_seconds: int = 15
    # Reminders, medicine alerts and sending: checked this often, apart from the slower jobs.
    worker_fast_poll_seconds: int = Field(5, ge=1, le=60)
    notification_max_attempts: int = 5

    # Weather Agent (Open-Meteo: no key; free tier is for non-commercial use)
    open_meteo_base_url: str = "https://api.open-meteo.com/v1"
    open_meteo_geocoding_url: str = "https://geocoding-api.open-meteo.com/v1"
    open_meteo_air_url: str = "https://air-quality-api.open-meteo.com/v1"
    # Turns "use my location" coordinates into a town name (OpenStreetMap Nominatim, city level).
    reverse_geocoding_url: str = "https://nominatim.openstreetmap.org"
    weather_check_minutes: int = 30

    # Email Agent (Gmail)
    # How often Gmail is checked: by the worker, and by an open Email page (which also
    # reloads its list this often). 1 minute to 1 day.
    gmail_sync_interval_minutes: int = Field(5, ge=1, le=1440)
    gmail_initial_sync_days: int = 14

    # News Agent: RSS feeds are fetched globally, then ranked per user.
    # News isn't stored: the feeds are fetched when someone reads and kept this long in memory.
    news_refresh_minutes: int = Field(10, ge=1, le=120)
    news_max_age_hours: int = 48
    news_llm_summaries_per_run: int = 20

    # Travel Agent. Estimates are in this currency; nothing is ever booked or paid.
    travel_currency: str = "GBP"
    travel_check_minutes: int = 60

    # Notification Agent — WhatsApp Cloud API (Meta). Templates must be approved in
    # WhatsApp Manager; each has one body variable {{1}}.
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_api_version: str = "v21.0"
    whatsapp_template_alert: str = "personal_ai_agent_alert"
    whatsapp_template_code: str = "personal_ai_agent_code"
    whatsapp_template_language: str = "en"
    # Incoming messages (replies like STOP) arrive at /api/v1/webhooks/whatsapp. The app
    # secret checks each delivery's signature; the verify token answers Meta's set-up check.
    # Empty: the webhook is off.
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = ""

    # Model gateway: any OpenAI-compatible Chat Completions API (OpenAI, Ollama, LiteLLM…).
    # Leave LLM_BASE_URL empty to run without a model (rule-based fallbacks).
    # Reading text out of scanned pages and photos uses Tesseract, run on this server. Empty:
    # found on PATH. Without it scanned files are kept but can't be searched.
    tesseract_cmd: str = ""
    ocr_languages: str = "eng"  # Tesseract language codes, joined with "+" (for example eng+hin)
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model_fast: str = ""
    llm_model_general: str = ""
    llm_timeout_seconds: int = 45
    # OpenAI-compatible embeddings endpoint, used by document search. Empty disables vector
    # search; keyword search remains available.
    llm_embedding_model: str = ""
    llm_embedding_dimensions: int = Field(768, ge=768, le=768)
    # The chat assistant calls tools, which needs a capable model. Empty: the general model.
    llm_model_assistant: str = ""
    # How long a chat reply may take to start. Local models can need most of a minute to read
    # the prompt before the first word, so this is longer than llm_timeout_seconds.
    llm_chat_timeout_seconds: int = 120
    # Messages one user can send the assistant per day (each one may make several model calls).
    assistant_daily_messages: int = 200
    # Conversations untouched for this long are deleted.
    assistant_retention_days: int = 90
    # Old notifications (they quote emails, medicines, briefs) and the audit log.
    notification_retention_days: int = 90
    audit_retention_days: int = 365

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [o.strip() for o in value.split(",") if o.strip()]
        return value

    def production_problems(self) -> list[str]:
        """Settings that are fine on a laptop but unsafe on a server. Empty when OK."""
        if self.app_env not in {"staging", "production"}:
            return []
        problems = []
        if len(self.jwt_signing_key) < 32 or "change_me" in self.jwt_signing_key:
            problems.append("JWT_SIGNING_KEY must be a random value of at least 32 characters")
        if not self.token_encryption_key:
            problems.append("TOKEN_ENCRYPTION_KEY must be set")
        if self.auth_dev_login_enabled:
            problems.append("AUTH_DEV_LOGIN_ENABLED must be false")
        if "*" in self.cors_allowed_origins:
            problems.append("CORS_ALLOWED_ORIGINS must list origins, not *")
        if "change_me" in self.database_url:
            problems.append("DATABASE_URL still uses the example password")
        built = self.database_url == self._postgres_url(self.postgres_db)
        if built and len(self.postgres_password) < 12:
            problems.append("DB_PASSWORD (POSTGRES_PASSWORD) must be a strong password "
                            "(12+ characters)")
        if not self.google_integration_redirect_uri.startswith("https://"):
            problems.append("GOOGLE_INTEGRATION_REDIRECT_URI must use https")
        if (self.microsoft_client_id
                and not self.microsoft_integration_redirect_uri.startswith("https://")):
            problems.append("MICROSOFT_INTEGRATION_REDIRECT_URI must use https")
        if self.llm_base_url and not self.llm_base_url.startswith("https://"):
            problems.append("LLM_BASE_URL must use https")
        if self.smtp_host in {"", "127.0.0.1", "localhost"}:
            problems.append("SMTP_HOST must point at your email provider")
        if not self.web_base_url.startswith("https://"):
            problems.append("WEB_BASE_URL must be the website's https:// address")
        if not self.rate_limit_enabled:
            problems.append("RATE_LIMIT_ENABLED must be true")
        if any(p.startswith(("http:", "exp:")) for p in self.integration_return_prefixes):
            problems.append("INTEGRATION_RETURN_PREFIXES must not allow http:// or exp://")
        return problems

    def require_safe(self) -> None:
        problems = self.production_problems()
        if problems:
            raise RuntimeError(f"Unsafe {self.app_env} settings: " + "; ".join(problems))

    @property
    def dev_login_allowed(self) -> bool:
        # Never available outside a local machine, whatever the flag says.
        return self.app_env == "local" and self.auth_dev_login_enabled


@lru_cache
def get_settings() -> Settings:
    return Settings()
