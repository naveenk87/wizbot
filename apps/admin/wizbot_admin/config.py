"""Settings for the admin app, read from environment variables (see .env.example)."""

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
    app_env: str = "development"
    database_url: str = "sqlite:///./admin-dev.db"
    session_secret: str = ""
    session_cookie_name: str = "wizbot_session"
    session_ttl_hours: int = 12
    session_cookie_secure: bool = False
    login_rate_limit_attempts: int = 5
    login_rate_limit_window_seconds: int = 300
    login_rate_limit_ip_attempts: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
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
        )

    def validate(self) -> None:
        if self.app_env not in DEV_ENVS and len(self.session_secret) < 32:
            raise RuntimeError(
                "SESSION_SECRET must be set to at least 32 characters outside development and test"
            )

    @property
    def effective_session_secret(self) -> str:
        # A fixed fallback keeps local development friction-free; validate() blocks it elsewhere.
        return self.session_secret or "dev-only-insecure-session-secret-change-me"
