"""Application settings, loaded from environment variables and validated at startup."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False, env_ignore_empty=True)

    # --- application ---
    app_name: str = "TMail"
    environment: Literal["development", "test", "production"] = "development"
    secret_key: SecretStr = Field(min_length=32)
    log_level: str = "INFO"
    api_prefix: str = "/api/v1"
    frontend_url: str = "http://localhost:5173"
    cors_origins: list[str] = ["http://localhost:5173"]

    # --- JWT / cookies ---
    jwt_algorithm: Literal["HS256"] = "HS256"
    access_token_ttl_minutes: int = Field(15, ge=1, le=60)
    refresh_token_ttl_days: int = Field(30, ge=1, le=90)
    refresh_reuse_grace_seconds: int = Field(10, ge=0, le=60)
    cookie_secure: bool = True
    cookie_domain: str | None = None
    cookie_samesite: Literal["lax", "strict"] = "lax"

    # --- databases ---
    database_url: str  # postgresql+asyncpg://user:pass@host:5432/db
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str | None = None  # defaults to redis_url

    # --- mail domain ---
    mail_domain: str = "techomato.com"
    mail_hostname: str = "mail.techomato.com"
    reserved_usernames: list[str] = []  # extra names on top of the built-in list

    # --- system mail (verification / welcome / reset) via Postfix submission ---
    smtp_host: str = "mail.techomato.com"
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True
    smtp_timeout_seconds: int = 20
    system_mail_from: str = "TMail <no-reply@techomato.com>"

    # --- IMAP (mailbox access as the Dovecot master user) ---
    imap_host: str = "mail.techomato.com"
    imap_port: int = 993
    imap_ssl: bool = True
    imap_verify_tls: bool = True
    imap_pool_per_user: int = Field(3, ge=1, le=8)  # Dovecot: mail_max_userip_connections defaults to 10
    imap_idle_enabled: bool = True  # push new INBOX mail over the WebSocket
    imap_pool_idle_seconds: int = Field(120, ge=5, le=1500)  # well under Dovecot's 30 min autologout

    # --- user mail submission: API -> existing Postfix 587 -> Brevo ---
    # SMTP AUTH as "<sender>*<master>" (Dovecot SASL, master-users-smtp). Postfix 587 has no sender checks,
    # so the API alone enforces From = the signed-in user. Dev: Mailpit catches everything.
    submission_host: str = "mail.techomato.com"
    submission_port: int = 587
    submission_starttls: bool = True
    submission_verify_tls: bool = True
    undo_send_seconds: int = Field(5, ge=0, le=30)
    daily_send_limit: int = Field(50, ge=1)  # recipients per user per day (admins can override per user)
    max_recipients: int = Field(50, ge=1, le=500)
    max_message_size_mb: int = Field(25, ge=1, le=50)

    # --- MariaDB virtual mailbox DB (existing `mailserver` schema) ---
    # Empty disables provisioning (local UI work only); required in production.
    mariadb_url: str | None = None
    # Scheme for hashes written to virtual_users.password. Must be one Dovecot accepts (`doveadm pw -l`).
    mailbox_password_scheme: Literal["SHA512-CRYPT", "ARGON2ID"] = "SHA512-CRYPT"
    # Dovecot master user the API logs in as ("<mailbox>*<master>"); see docs/PHASE2_SERVER_CHANGES.md.
    dovecot_master_user: str | None = None
    dovecot_master_password: SecretStr | None = None
    dovecot_master_separator: str = "*"
    mailbox_default_folders: list[str] = ["Drafts", "Sent", "Junk", "Trash", "Archive"]
    provisioning_max_retries: int = Field(6, ge=0, le=20)

    # --- limits ---
    default_mailbox_quota_mb: int = 1024
    max_accounts_per_recovery_email: int = Field(1, ge=1)
    # open: anyone can sign up; invite: only with an admin's single-use invite link; closed: nobody.
    registration_mode: Literal["open", "invite", "closed"] = "invite"
    invite_ttl_days: int = Field(7, ge=1, le=30)
    register_rate_limit: int = 5  # per IP per hour
    login_rate_limit_ip: int = 30  # per IP per 15 min
    login_max_failures_account: int = 5  # per account per 15 min

    # --- tokens ---
    email_verification_ttl_hours: int = 24
    password_reset_ttl_minutes: int = 30

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @model_validator(mode="after")
    def _check_production_safety(self) -> "Settings":
        if not (self.dovecot_master_user and self.dovecot_master_password):  # IMAP and 587 both log in with it
            raise ValueError("DOVECOT_MASTER_USER and DOVECOT_MASTER_PASSWORD are required")
        if self.is_production:
            problems = []
            if self.registration_mode == "open":  # no CAPTCHA: anyone could script sign-ups
                problems.append("REGISTRATION_MODE=open is not allowed in production")
            if not self.cookie_secure:
                problems.append("COOKIE_SECURE must be true in production")
            if not self.smtp_starttls:
                problems.append("SMTP_STARTTLS must be true in production")
            if not (self.submission_starttls and self.submission_verify_tls):
                problems.append("SUBMISSION_STARTTLS and SUBMISSION_VERIFY_TLS must be true in production")
            if not (self.imap_ssl and self.imap_verify_tls):
                problems.append("IMAP_SSL and IMAP_VERIFY_TLS must be true in production")
            if "change-me" in self.secret_key.get_secret_value():
                problems.append("SECRET_KEY still has the example value")
            if not (self.mariadb_url and self.dovecot_master_user and self.dovecot_master_password):
                problems.append("MARIADB_URL, DOVECOT_MASTER_USER and DOVECOT_MASTER_PASSWORD are required")
            if any(o == "*" or o.startswith("http://") for o in self.cors_origins):
                problems.append("CORS_ORIGINS must be explicit https origins in production")
            if problems:
                raise ValueError("; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
