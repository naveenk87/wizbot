"""Settings, read from environment variables (see the repository's .env.example)."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    log_level: str = "info"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    database_url: str = "postgresql+psycopg://wizbot:change-me@localhost:5432/wizbot"

    # WhatsApp Business (Meta Cloud API). Used by the webhook and reply tasks.
    whatsapp_graph_base_url: str = "https://graph.facebook.com"
    whatsapp_api_version: str = "v21.0"
    whatsapp_phone_number_id: str = ""
    whatsapp_business_account_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_webhook_verify_token: str = ""
    # Business that WHATSAPP_PHONE_NUMBER_ID belongs to, until WIZ-3 stores numbers per business.
    whatsapp_business_id: str = "default"


@lru_cache
def get_settings() -> Settings:
    return Settings()
