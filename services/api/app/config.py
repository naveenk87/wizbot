"""Settings, read from environment variables (see the repository's .env.example).

Purpose:
    One typed place for every setting the API reads: environment, logging, server, database,
    WhatsApp Cloud API credentials and sending (WIZ-12), the webhook call log,
    media storage, the conversations API's service keys, the privacy page, chat history
    for answers, the customer stage date job, customer summary retention, auto-replies and
    room availability and rates from MeruSync's Book Now endpoint (WIZ-47, WIZ-49).

How it is used:
    app.main.create_app takes a Settings (tests build one with tests.conftest.make_settings);
    otherwise get_settings() reads the environment and a local .env file once.
    migrations/env.py falls back to get_settings().database_url.

Contents:
    Settings: the pydantic-settings model; each field maps to an upper-case environment variable.
    get_settings(): the cached Settings for this process.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Every API setting, read from the upper-case environment variable of the same name."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    log_level: str = "info"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    database_url: str = "postgresql+psycopg://wizbot:change-me@localhost:5432/wizbot"

    # Conversations API (WIZ-11). Internal callers (the admin backend, the chatbot) send
    # `Authorization: Bearer <key>` with one of these comma-separated keys, plus `X-Business-Id`.
    # Empty means every /v1 request is refused with 401.
    api_service_keys: str = ""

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

    # Sending messages (WIZ-12, app.services.whatsapp_send). Each Graph API call may take
    # SEND_TIMEOUT seconds; 429, 5xx and connection failures are tried up to SEND_ATTEMPTS
    # times with exponential backoff from SEND_BACKOFF. Free-form text is only allowed within
    # SERVICE_WINDOW_HOURS of the customer's last message (WhatsApp's customer service window).
    # A status webhook for a wamid we don't know yet waits up to STATUS_MATCH_WAIT seconds
    # while a send is in flight, in case it arrived before the API's answer was saved.
    whatsapp_send_timeout_seconds: float = 15.0
    whatsapp_send_attempts: int = 3
    whatsapp_send_backoff_seconds: float = 1.0
    whatsapp_service_window_hours: float = 24.0
    whatsapp_status_match_wait_seconds: float = 3.0

    # Webhook call log (WIZ-24): every request to /webhooks/whatsapp is stored for the admin's
    # Webhook log page, then deleted after the retention period. 0 days keeps rows forever.
    webhook_log_enabled: bool = True
    webhook_log_retention_days: int = 30
    webhook_log_purge_interval_seconds: int = 3600
    # Bodies longer than this are stored cut short (and without the parsed JSON).
    webhook_log_max_body_bytes: int = 256 * 1024

    # Media from inbound messages (WIZ-10): downloaded from the Graph API and kept in local files
    # (development) or an S3-compatible bucket. S3 credentials come from boto3's usual sources,
    # such as AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY or an instance role.
    media_storage_backend: Literal["local", "s3"] = "local"
    media_local_dir: str = "var/media"
    media_s3_bucket: str = ""
    media_s3_prefix: str = "whatsapp-media/"
    media_s3_region: str = ""
    # For S3-compatible stores such as MinIO or R2. Empty means AWS S3.
    media_s3_endpoint_url: str = ""
    media_download_attempts: int = 3
    media_download_backoff_seconds: float = 1.0
    media_download_timeout_seconds: float = 30.0
    # WhatsApp's own limit is 100 MB (documents); anything bigger is refused.
    media_max_bytes: int = 100 * 1024 * 1024
    # Signed media links from GET /v1/media/{id} (WIZ-11). The secret signs links to locally
    # stored files; empty uses a random secret per process, so links stop working on restart and
    # don't work across instances. S3 links are presigned by S3 instead.
    media_url_secret: str = ""
    media_url_ttl_seconds: int = 300

    # Public privacy policy at GET /privacy (WIZ-37), the Privacy Policy URL in the Meta app.
    # Empty contact email leaves the page's email line out.
    privacy_operator_name: str = "WizBot"
    privacy_contact_email: str = ""
    privacy_last_updated: str = "8 December 2026"

    # Chat history for answers to WhatsApp messages (WIZ-36, app.services.chat_history): the
    # last N messages of the conversation (0 = off), their token budget, how old a message may
    # be (WhatsApp's 24h service window), and how many previous customer turns join the
    # question for retrieval. Read by the reply code (WIZ-12); same names as the admin's.
    chat_history_messages: int = 10
    chat_history_tokens: int = 1000
    chat_history_max_age_hours: float = 24.0
    chat_history_retrieval_turns: int = 1

    # Customer stages (WIZ-39, app.services.customer_stages): an hourly job moves booked ->
    # staying on the confirmed check-in date and on to past the day after check-out, by the
    # date in CUSTOMER_STAGE_TIMEZONE. Either flag false turns the job off; the stage API
    # keeps working. Same names as the admin's.
    customer_stages_enabled: bool = True
    customer_stage_auto_advance: bool = True
    customer_stage_timezone: str = "Europe/London"
    customer_stage_check_interval_seconds: int = 3600

    # Customer summaries (WIZ-38, app.services.customer_summaries): a daily clean-up deletes a
    # summary this many days after its contact was last seen (0 keeps them forever). The
    # summary is generated and used by the admin (CUSTOMER_SUMMARY_* there, same names).
    customer_summary_retention_days: int = 90
    # False leaves the summary out of auto-reply context (the admin's flag of the same name
    # also turns generation off).
    customer_summary_enabled: bool = True
    # LLM call log (WIZ-41): the admin keeps every prompt sent to the AI model (customer
    # messages and the summary included) for this many days (0: until deleted). The API only
    # states it on /privacy; set it to the admin's LLM_CALL_LOG_RETENTION_DAYS.
    llm_call_log_retention_days: int = 14
    # RESET CHAT (WIZ-50, app.services.chat_reset): a customer who sends exactly RESET CHAT
    # has their stored chat, summary and stage deleted and gets a confirmation. False stores
    # the text as an ordinary message.
    chat_reset_enabled: bool = True

    # Auto-replies to inbound messages (WIZ-40, app.services.auto_reply). AUTO_REPLY_ENABLED is
    # the global kill switch over every business's own switch (which starts off). A job waits
    # DEBOUNCE seconds so a burst gets one reply; messages older than MAX_AGE (by WhatsApp's
    # timestamp) are skipped; the admin call is retried up to MAX_ATTEMPTS; at most
    # MAX_PER_CONVERSATION_PER_HOUR replies per chat; the fallback text goes out at most once
    # per chat per FALLBACK_COOLDOWN_MINUTES. The worker polls every POLL_INTERVAL seconds.
    auto_reply_enabled: bool = False
    auto_reply_debounce_seconds: float = 5.0
    auto_reply_max_age_seconds: int = 600
    auto_reply_max_attempts: int = 3
    auto_reply_max_per_conversation_per_hour: int = 20
    auto_reply_fallback_text: str = (
        "Thanks for your message. I'll check with the team and get back to you shortly."
    )
    auto_reply_fallback_cooldown_minutes: int = 60
    # WIZ-59: the reply to a transfer screenshot sent after a discount offer.
    auto_reply_deposit_ack_text: str = (
        "Thank you for sending the transfer. The team will block the room and confirm shortly."
    )
    # WIZ-77: sent when the admin's handoff check says the customer needs a person (asked for
    # one, rude, agitated or unhappy with the answer); the chat is then paused until a team
    # member presses Resume on the Chats page. The check itself is the admin's
    # AUTO_REPLY_HANDOFF_ENABLED. Any wording with the same meaning works.
    auto_reply_handoff_text: str = "One of our team members will get back to you shortly."
    # WIZ-77: a status for a wamid WizBot never sent is taken as a team member's reply from
    # the WhatsApp Business app and pauses the chat, like an smb_message_echoes webhook.
    team_reply_pause_on_unknown_status: bool = True
    auto_reply_poll_interval_seconds: float = 1.0
    # A running job whose worker went away is retried after this long.
    auto_reply_lease_seconds: int = 120
    # The admin app that writes the answers (POST /internal/replies), and one of its
    # ADMIN_INTERNAL_KEYS. The admin's ANSWER_TIMEOUT_SECONDS, plus a margin.
    admin_base_url: str = "http://localhost:3000"
    admin_internal_key: str = ""
    answer_timeout_seconds: float = 30.0

    # Room availability and nightly rates from MeruSync's Book Now endpoint (WIZ-49, replacing
    # WIZ-47's calendar feeds; app.services.availability). Off by default.
    # AVAILABILITY_PROPERTIES is plain JSON (MeruSync's supplier id is public), per business id:
    #   {"default": {"supplier_id": "12358",
    #                "book_url": "https://app.merusync.com/booknow/grand-beach-villa-24726",
    #                "units": [{"key": "room-1", "unit": "Room 1", "room_id": 23898,
    #                           "room_code": "R1"}, ...,
    #                          {"key": "full-house", "unit": "Full House", "room_id": 23904,
    #                           "scope": "full_house", "covers": ["room-1", ..., "room-6"]}]}}
    # A unit is matched by room_id, else room_name, else its unit name. One request per
    # business is made every POLL_SECONDS for today up to HORIZON_DAYS ahead, each try waiting
    # FETCH_TIMEOUT seconds, up to FETCH_ATTEMPTS tries with backoff; the last good copy is
    # kept, and data older than STALE_MINUTES is not used to answer guests. WIZ-63: every 15
    # minutes, stale after 45, so one failed poll (next try at about 31 minutes) is tolerated.
    availability_enabled: bool = False
    availability_properties: str = ""
    availability_poll_seconds: int = 900
    availability_fetch_timeout_seconds: float = 15.0
    availability_fetch_attempts: int = 3
    availability_stale_minutes: int = 45
    availability_horizon_days: int = 120

    @field_validator("customer_stage_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        """CUSTOMER_STAGE_TIMEZONE must be an IANA name, so a typo fails at start-up."""
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def service_keys(self) -> list[str]:
        """API_SERVICE_KEYS as a list, without blanks."""
        return [key.strip() for key in self.api_service_keys.split(",") if key.strip()]


@lru_cache
def get_settings() -> Settings:
    """Read Settings from the environment once, then return the cached instance."""
    return Settings()
