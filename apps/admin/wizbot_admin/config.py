"""Settings for the admin app, read from environment variables (see .env.example).

Purpose:
    One frozen Settings object for the admin app: environment, database, session cookie, login
    rate limits and who may read the webhook call log, with a check that production has a real
    session secret.

How it is used:
    wizbot_admin.main.create_app uses Settings.from_env() unless it is given Settings (tests
    build them with tests.conftest.make_settings), then calls validate().

Contents:
    DEV_ENVS: environments allowed to run without SESSION_SECRET and secure cookies.
    Settings: the settings; from_env() reads them, validate() checks the session secret,
    effective_session_secret falls back to a development-only secret, and
    can_view_webhook_log(email) decides who sees the Webhook log page.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

DEV_ENVS = {"development", "test"}


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip() else default


@dataclass(frozen=True)
class Settings:
    """Admin app settings. Build with from_env(), or directly in tests."""

    app_env: str = "development"
    database_url: str = "sqlite:///./admin-dev.db"
    session_secret: str = ""
    session_cookie_name: str = "wizbot_session"
    session_ttl_hours: int = 12
    session_cookie_secure: bool = False
    login_rate_limit_attempts: int = 5
    login_rate_limit_window_seconds: int = 300
    login_rate_limit_ip_attempts: int = 30
    # The API's database, where the webhook call log lives (WIZ-24). Empty means database_url.
    webhook_log_database_url: str = ""
    # Admins allowed to see the webhook log. Empty: everyone in development and test, nobody
    # elsewhere, until connecting WhatsApp (WIZ-3) ties each number to one business.
    webhook_log_admin_emails: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> "Settings":
        """Read the settings from environment variables, with the defaults above."""
        app_env = os.environ.get("APP_ENV", "development").strip() or "development"
        return cls(
            app_env=app_env,
            database_url=os.environ.get("ADMIN_DATABASE_URL")
            or os.environ.get("DATABASE_URL")
            or cls.database_url,
            session_secret=os.environ.get("SESSION_SECRET", ""),
            session_cookie_name=os.environ.get("SESSION_COOKIE_NAME") or cls.session_cookie_name,
            session_ttl_hours=_int("SESSION_TTL_HOURS", cls.session_ttl_hours),
            # Secure cookies by default everywhere except local development and tests.
            session_cookie_secure=_bool(
                os.environ.get("SESSION_COOKIE_SECURE"), app_env not in DEV_ENVS
            ),
            login_rate_limit_attempts=_int("LOGIN_RATE_LIMIT_ATTEMPTS", cls.login_rate_limit_attempts),
            login_rate_limit_window_seconds=_int(
                "LOGIN_RATE_LIMIT_WINDOW_SECONDS", cls.login_rate_limit_window_seconds
            ),
            login_rate_limit_ip_attempts=_int(
                "LOGIN_RATE_LIMIT_IP_ATTEMPTS", cls.login_rate_limit_ip_attempts
            ),
            webhook_log_database_url=os.environ.get("WEBHOOK_LOG_DATABASE_URL")
            or os.environ.get("DATABASE_URL")
            or "",
            webhook_log_admin_emails=frozenset(
                e.strip().lower()
                for e in os.environ.get("WEBHOOK_LOG_ADMIN_EMAILS", "").split(",")
                if e.strip()
            ),
        )

    def validate(self) -> None:
        """Refuse to start outside development and test without a 32+ character secret."""
        if self.app_env not in DEV_ENVS and len(self.session_secret) < 32:
            raise RuntimeError(
                "SESSION_SECRET must be set to at least 32 characters outside development and test"
            )

    @property
    def effective_webhook_log_database_url(self) -> str:
        """The webhook log's database as a sync SQLAlchemy URL (the API uses async drivers)."""
        url = self.webhook_log_database_url or self.database_url
        return url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg")

    def can_view_webhook_log(self, email: str) -> bool:
        """Whether this admin may see the webhook log (see webhook_log_admin_emails)."""
        if self.webhook_log_admin_emails:
            return email.strip().lower() in self.webhook_log_admin_emails
        return self.app_env in DEV_ENVS

    @property
    def effective_session_secret(self) -> str:
        """SESSION_SECRET, or a fixed development-only fallback."""
        # A fixed fallback keeps local development friction-free; validate() blocks it elsewhere.
        return self.session_secret or "dev-only-insecure-session-secret-change-me"
