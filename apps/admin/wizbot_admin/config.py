"""Settings for the admin app, read from environment variables (see .env.example).

Purpose:
    One frozen Settings object for the admin app: environment, database, session cookie, login
    rate limits, who may read the webhook call log, how to reach the messaging API for the
    Chats page (WIZ-27), the Knowledge page's text and file limits (WIZ-6), and knowledge
    ingestion: chunk sizes, URL fetching, embedding provider and vector store (WIZ-5), the model
    registry and Ollama (WIZ-32), answers from the knowledge (WIZ-34), chat history (WIZ-36),
    customer stages (WIZ-39), customer summaries (WIZ-38) and the internal keys services/api
    uses to ask for auto-replies (WIZ-40), the default welcome line for first replies (WIZ-42),
    and the LLM call log (WIZ-41), with a check that
    production has a real session secret.

How it is used:
    wizbot_admin.main.create_app uses Settings.from_env() unless it is given Settings (tests
    build them with tests.conftest.make_settings), then calls validate().

Contents:
    DEV_ENVS: environments allowed to run without SESSION_SECRET and secure cookies.
    Settings: the settings; from_env() reads them, validate() checks the session secret,
    effective_session_secret falls back to a development-only secret, and
    can_view_webhook_log(email) decides who sees the Webhook log page, and
    api_business_id_for(business_id) maps an admin business to the API's business id, and
    admin_business_id_for(api_business_id, business_ids) maps back (WIZ-40 auto-replies).
    can_view_llm_log(email) and can_view_all_llm_calls(email) decide who sees the LLM call
    log and every business's calls in it (WIZ-41).
    parse_business_map(raw): reads CHATS_BUSINESS_MAP.
    parse_prices(raw): reads LLM_PRICES (USD per million input/output tokens per model).
    model_overrides_from_env(environ): the MODEL_<KIND>_<TASK> variables (WIZ-32).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .greeting import DEFAULT_GREETING

DEV_ENVS = {"development", "test"}


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip() else default


def parse_business_map(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse "admin-id=api-id,admin-id=api-id" into pairs, skipping blanks and malformed parts."""
    pairs = []
    for part in raw.split(","):
        admin_id, sep, api_id = part.partition("=")
        if sep and admin_id.strip() and api_id.strip():
            pairs.append((admin_id.strip(), api_id.strip()))
    return tuple(pairs)


def parse_prices(raw: str) -> tuple[tuple[str, float, float], ...]:
    """Parse "provider:model=in/out,..." (USD per million tokens) into (key, in, out) triples.

    The key is "provider:model" as written (a model with colons, like qwen3:4b-instruct, keeps
    them). Blank and malformed parts are skipped.
    """
    prices = []
    for part in raw.split(","):
        key, sep, value = part.strip().rpartition("=")
        if not sep or ":" not in key:
            continue
        inp, slash, out = value.partition("/")
        try:
            prices.append((key.strip(), float(inp), float(out) if slash else float(inp)))
        except ValueError:
            continue
    return tuple(prices)


def _emails(name: str) -> frozenset[str]:
    return frozenset(e.strip().lower() for e in os.environ.get(name, "").split(",") if e.strip())


def model_overrides_from_env(environ) -> tuple[tuple[str, str], ...]:
    """MODEL_<KIND>_<TASK>=provider:model variables, sorted by name (see wizbot_admin.ai)."""
    return tuple(sorted((k, v) for k, v in environ.items() if k.startswith("MODEL_")))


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
    # The messaging API (services/api) that serves conversations and messages (WIZ-11, WIZ-27).
    api_base_url: str = "http://localhost:8000"
    # One of the API's API_SERVICE_KEYS. The admin checks its own session, then calls the API.
    api_service_key: str = ""
    # Admin businesses.id -> the API's business_id, until connecting WhatsApp (WIZ-3) stores it.
    chats_business_map: tuple[tuple[str, str], ...] = ()
    # In development and test only, businesses missing from the map use this API business id
    # (the API's WHATSAPP_BUSINESS_ID). Elsewhere an unmapped business sees no chats.
    chats_fallback_business_id: str = "default"
    # Knowledge page (WIZ-6). KNOWLEDGE_MAX_TEXT_CHARS is shared with ingestion (WIZ-5).
    knowledge_max_text_chars: int = 200_000
    knowledge_max_file_bytes: int = 10 * 1024 * 1024
    # Knowledge ingestion (WIZ-5): chunking, limits, URL fetching, workers and the vector store.
    knowledge_chunk_tokens: int = 500
    knowledge_chunk_overlap_tokens: int = 75
    # Most text extracted from one file or web page (pasted text uses knowledge_max_text_chars).
    knowledge_max_extracted_chars: int = 1_000_000
    knowledge_url_max_bytes: int = 5 * 1024 * 1024
    knowledge_url_timeout_seconds: float = 15.0
    knowledge_workers: int = 2
    # auto (pgvector on Postgres, else sql), pgvector, or sql.
    knowledge_vector_store: str = "auto"
    # Embeddings: "openai" (any OpenAI-compatible endpoint) or "hashing" (offline, dev/tests).
    # Empty means hashing in development and not connected anywhere else.
    embedding_provider: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_api_key: str = ""
    embedding_api_base_url: str = "https://api.openai.com/v1"
    # 0 means the provider's default (1536 for openai, 384 for hashing).
    embedding_dimensions: int = 0
    embedding_send_dimensions: bool = True
    # Model registry (WIZ-32, wizbot_admin.ai): a YAML file of task -> provider/model (empty uses
    # the shipped default_models.yaml), and MODEL_<KIND>_<TASK> overrides as (name, value) pairs.
    # EMBEDDING_PROVIDER above, when set, still configures the "knowledge" embedding task.
    models_config: str = ""
    model_overrides: tuple[tuple[str, str], ...] = ()
    ollama_base_url: str = "http://localhost:11434"
    ollama_timeout_seconds: float = 120.0
    # Claude (WIZ-35): the key for model tasks with provider "anthropic" (never logged; kept out
    # of repr), and the per-request timeout, kept below answer_timeout_seconds so the SDK's
    # own timeout fires first.
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_timeout_seconds: float = 20.0
    # Reply cap for every anthropic task (thinking counts against it), and chat_reply's effort
    # ("" uses the model's default). A task's own max_tokens/effort option wins over these.
    anthropic_max_tokens: int = 2048
    anthropic_chat_reply_effort: str = "low"
    # When the knowledge embedding model changes dimensions, drop and rebuild the vector table
    # on start-up and re-embed everything. Defaults to on in development and test only;
    # elsewhere run `python -m wizbot_admin.reembed` (see README).
    knowledge_reembed_on_model_change: bool = False
    # Answers from the knowledge (WIZ-34, wizbot_admin.answering), shared with WhatsApp replies.
    # Chunks scoring under answer_min_score are dropped; with none left the LLM isn't called.
    answer_top_k: int = 5
    answer_min_score: float = 0.5
    answer_context_tokens: int = 2500
    answer_timeout_seconds: float = 30.0
    # Chat history in answers (WIZ-36): the last N turns of the customer's conversation (0 = off),
    # their token budget (oldest dropped first), how old a turn may be (WhatsApp's 24h service
    # window), and how many previous customer turns join the question for retrieval.
    chat_history_messages: int = 10
    chat_history_tokens: int = 1000
    chat_history_max_age_hours: float = 24.0
    chat_history_retrieval_turns: int = 1
    # Customer stages (WIZ-39): false sends no stage section in answer prompts, and hides the
    # Stage section on the Chats panel and "Answer as" on the Ask page. The date job that
    # moves stages on runs in services/api (CUSTOMER_STAGE_AUTO_ADVANCE and friends).
    customer_stages_enabled: bool = True
    # Customer summaries (WIZ-38, wizbot_admin.customer_summary): false turns generation, the
    # Chats panel section and the <customer> block in answers off together. The background
    # refresh after a reply (WIZ-12) runs at most once per min_interval; the block's token
    # budget; the summarise model's timeout; and the history window used when a summary is
    # sent (instead of chat_history_messages). Retention runs in services/api
    # (CUSTOMER_SUMMARY_RETENTION_DAYS).
    customer_summary_enabled: bool = True
    customer_summary_min_interval_seconds: int = 120
    customer_summary_tokens: int = 300
    customer_summary_timeout_seconds: float = 30.0
    chat_history_messages_with_summary: int = 4
    # Auto-replies (WIZ-40): keys services/api may send to /internal/... as a bearer token
    # (its ADMIN_INTERNAL_KEY). Empty closes the internal endpoints (401). Never logged.
    admin_internal_keys: tuple[str, ...] = field(default=(), repr=False)
    # Welcome line (WIZ-42, wizbot_admin.greeting): the default opening of the first reply to a
    # new enquirer, for businesses that haven't set their own on the Chats page.
    reply_greeting: str = DEFAULT_GREETING
    # Handoff to a person (WIZ-77, wizbot_admin.handoff): every WhatsApp message is checked
    # first (keywords, then the "handoff_check" model within HANDOFF_TIMEOUT_SECONDS) for a
    # customer who asks for a person, is rude or agitated, or is unhappy with the bot's answer.
    # services/api then sends its AUTO_REPLY_HANDOFF_TEXT and pauses the chat. False skips it.
    auto_reply_handoff_enabled: bool = True
    handoff_timeout_seconds: float = 8.0
    # Room availability in replies (WIZ-47, WIZ-49, wizbot_admin.availability). services/api
    # caches MeruSync's rooms and rates (its AVAILABILITY_* settings) and sends them with each
    # reply; false here ignores them. Dates are read from the chat by the "extract" model within
    # EXTRACT_TIMEOUT seconds, relative to today in AVAILABILITY_TIMEZONE (the property's), and
    # a stay may be at most MAX_NIGHTS nights. WIZ-79: a check-in MAX_MONTHS_AHEAD calendar
    # months or more from today is not checked; the guest is told the team will get back to them.
    availability_enabled: bool = False
    availability_timezone: str = "Europe/London"
    availability_extract_timeout_seconds: float = 15.0
    availability_max_nights: int = 30
    availability_max_months_ahead: int = 3
    # LLM call log (WIZ-41, wizbot_admin.llm_log): one row per chat model call with the full
    # prompt and reply. ENABLED false records nothing; STORE_TEXT false keeps only metadata
    # (tokens, latency, model, status). Rows older than RETENTION_DAYS (0 = forever) are purged
    # every PURGE_INTERVAL_SECONDS; each text field is cut at MAX_CHARS.
    llm_call_log_enabled: bool = True
    llm_call_log_store_text: bool = True
    llm_call_log_retention_days: int = 14
    llm_call_log_purge_interval_seconds: int = 3600
    llm_call_log_max_chars: int = 200_000
    # Who may read it (same rules as the webhook log), and who sees every business's calls
    # (operators; empty: nobody, everyone else sees their own business's calls only).
    llm_log_admin_emails: frozenset[str] = frozenset()
    llm_log_all_businesses_emails: frozenset[str] = frozenset()
    # LLM_PRICES: (provider:model, USD per million input tokens, per million output tokens).
    # Ollama is always 0; a model not listed gets no estimate.
    llm_prices: tuple[tuple[str, float, float], ...] = ()

    @classmethod
    def from_env(cls) -> Settings:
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
            api_base_url=(os.environ.get("API_BASE_URL") or cls.api_base_url).rstrip("/"),
            api_service_key=os.environ.get("API_SERVICE_KEY", ""),
            chats_business_map=parse_business_map(os.environ.get("CHATS_BUSINESS_MAP", "")),
            chats_fallback_business_id=os.environ.get("CHATS_FALLBACK_BUSINESS_ID")
            or os.environ.get("WHATSAPP_BUSINESS_ID")
            or cls.chats_fallback_business_id,
            knowledge_max_text_chars=_int("KNOWLEDGE_MAX_TEXT_CHARS", cls.knowledge_max_text_chars),
            knowledge_max_file_bytes=_int("KNOWLEDGE_MAX_FILE_MB", 10) * 1024 * 1024,
            knowledge_chunk_tokens=_int("KNOWLEDGE_CHUNK_TOKENS", cls.knowledge_chunk_tokens),
            knowledge_chunk_overlap_tokens=_int(
                "KNOWLEDGE_CHUNK_OVERLAP_TOKENS", cls.knowledge_chunk_overlap_tokens
            ),
            knowledge_max_extracted_chars=_int(
                "KNOWLEDGE_MAX_EXTRACTED_CHARS", cls.knowledge_max_extracted_chars
            ),
            knowledge_url_max_bytes=_int("KNOWLEDGE_URL_MAX_MB", 5) * 1024 * 1024,
            knowledge_url_timeout_seconds=float(
                os.environ.get("KNOWLEDGE_URL_TIMEOUT_SECONDS") or cls.knowledge_url_timeout_seconds
            ),
            knowledge_workers=_int("KNOWLEDGE_WORKERS", cls.knowledge_workers),
            knowledge_vector_store=os.environ.get("KNOWLEDGE_VECTOR_STORE") or "auto",
            embedding_provider=os.environ.get("EMBEDDING_PROVIDER", ""),
            embedding_model=os.environ.get("EMBEDDING_MODEL") or cls.embedding_model,
            embedding_api_key=os.environ.get("EMBEDDING_API_KEY", ""),
            embedding_api_base_url=os.environ.get("EMBEDDING_API_BASE_URL")
            or cls.embedding_api_base_url,
            embedding_dimensions=_int("EMBEDDING_DIMENSIONS", 0),
            embedding_send_dimensions=_bool(os.environ.get("EMBEDDING_SEND_DIMENSIONS"), True),
            models_config=os.environ.get("MODELS_CONFIG", ""),
            model_overrides=model_overrides_from_env(os.environ),
            ollama_base_url=(os.environ.get("OLLAMA_BASE_URL") or cls.ollama_base_url).rstrip("/"),
            ollama_timeout_seconds=float(
                os.environ.get("OLLAMA_TIMEOUT_SECONDS") or cls.ollama_timeout_seconds
            ),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            anthropic_timeout_seconds=float(
                os.environ.get("ANTHROPIC_TIMEOUT_SECONDS") or cls.anthropic_timeout_seconds
            ),
            anthropic_max_tokens=_int("ANTHROPIC_MAX_TOKENS", cls.anthropic_max_tokens),
            anthropic_chat_reply_effort=os.environ.get(
                "ANTHROPIC_CHAT_REPLY_EFFORT", cls.anthropic_chat_reply_effort
            )
            .strip()
            .lower(),
            knowledge_reembed_on_model_change=_bool(
                os.environ.get("KNOWLEDGE_REEMBED_ON_MODEL_CHANGE"), app_env in DEV_ENVS
            ),
            answer_top_k=_int("ANSWER_TOP_K", cls.answer_top_k),
            answer_min_score=float(os.environ.get("ANSWER_MIN_SCORE") or cls.answer_min_score),
            answer_context_tokens=_int("ANSWER_CONTEXT_TOKENS", cls.answer_context_tokens),
            answer_timeout_seconds=float(
                os.environ.get("ANSWER_TIMEOUT_SECONDS") or cls.answer_timeout_seconds
            ),
            chat_history_messages=_int("CHAT_HISTORY_MESSAGES", cls.chat_history_messages),
            chat_history_tokens=_int("CHAT_HISTORY_TOKENS", cls.chat_history_tokens),
            chat_history_max_age_hours=float(
                os.environ.get("CHAT_HISTORY_MAX_AGE_HOURS") or cls.chat_history_max_age_hours
            ),
            chat_history_retrieval_turns=_int(
                "CHAT_HISTORY_RETRIEVAL_TURNS", cls.chat_history_retrieval_turns
            ),
            customer_stages_enabled=_bool(os.environ.get("CUSTOMER_STAGES_ENABLED"), True),
            customer_summary_enabled=_bool(os.environ.get("CUSTOMER_SUMMARY_ENABLED"), True),
            customer_summary_min_interval_seconds=_int(
                "CUSTOMER_SUMMARY_MIN_INTERVAL_SECONDS", cls.customer_summary_min_interval_seconds
            ),
            customer_summary_tokens=_int("CUSTOMER_SUMMARY_TOKENS", cls.customer_summary_tokens),
            customer_summary_timeout_seconds=float(
                os.environ.get("CUSTOMER_SUMMARY_TIMEOUT_SECONDS")
                or cls.customer_summary_timeout_seconds
            ),
            chat_history_messages_with_summary=_int(
                "CHAT_HISTORY_MESSAGES_WITH_SUMMARY", cls.chat_history_messages_with_summary
            ),
            admin_internal_keys=tuple(
                k.strip() for k in os.environ.get("ADMIN_INTERNAL_KEYS", "").split(",") if k.strip()
            ),
            reply_greeting=os.environ.get("REPLY_GREETING", cls.reply_greeting),
            auto_reply_handoff_enabled=_bool(os.environ.get("AUTO_REPLY_HANDOFF_ENABLED"), True),
            handoff_timeout_seconds=float(
                os.environ.get("HANDOFF_TIMEOUT_SECONDS") or cls.handoff_timeout_seconds
            ),
            availability_enabled=_bool(os.environ.get("AVAILABILITY_ENABLED"), False),
            availability_timezone=os.environ.get("AVAILABILITY_TIMEZONE")
            or cls.availability_timezone,
            availability_extract_timeout_seconds=float(
                os.environ.get("AVAILABILITY_EXTRACT_TIMEOUT_SECONDS")
                or cls.availability_extract_timeout_seconds
            ),
            availability_max_nights=_int("AVAILABILITY_MAX_NIGHTS", cls.availability_max_nights),
            availability_max_months_ahead=_int(
                "AVAILABILITY_MAX_MONTHS_AHEAD", cls.availability_max_months_ahead
            ),
            llm_call_log_enabled=_bool(os.environ.get("LLM_CALL_LOG_ENABLED"), True),
            llm_call_log_store_text=_bool(os.environ.get("LLM_CALL_LOG_STORE_TEXT"), True),
            llm_call_log_retention_days=_int(
                "LLM_CALL_LOG_RETENTION_DAYS", cls.llm_call_log_retention_days
            ),
            llm_call_log_purge_interval_seconds=_int(
                "LLM_CALL_LOG_PURGE_INTERVAL_SECONDS", cls.llm_call_log_purge_interval_seconds
            ),
            llm_call_log_max_chars=_int("LLM_CALL_LOG_MAX_CHARS", cls.llm_call_log_max_chars),
            llm_log_admin_emails=_emails("LLM_LOG_ADMIN_EMAILS"),
            llm_log_all_businesses_emails=_emails("LLM_LOG_ALL_BUSINESSES_EMAILS"),
            llm_prices=parse_prices(os.environ.get("LLM_PRICES", "")),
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

    def can_view_llm_log(self, email: str) -> bool:
        """Whether this admin may see the LLM call log (see llm_log_admin_emails, WIZ-41)."""
        if self.llm_log_admin_emails:
            return email.strip().lower() in self.llm_log_admin_emails
        return self.app_env in DEV_ENVS

    def can_view_all_llm_calls(self, email: str) -> bool:
        """Whether this admin sees every business's calls, not only their own (operators)."""
        return email.strip().lower() in self.llm_log_all_businesses_emails

    def api_business_id_for(self, business_id: str) -> str | None:
        """The API's business id for this admin business, or None if it has no chats yet."""
        for admin_id, api_id in self.chats_business_map:
            if admin_id == business_id:
                return api_id
        if self.app_env in DEV_ENVS and self.chats_fallback_business_id:
            return self.chats_fallback_business_id
        return None

    def admin_business_id_for(self, api_business_id: str, business_ids: list[str]) -> str | None:
        """The admin business whose knowledge answers an API business's messages (WIZ-40),
        the reverse of api_business_id_for. `business_ids` are the admin's businesses, used
        only for the development fallback: when the API business is
        chats_fallback_business_id and exactly one admin business exists, that one."""
        for admin_id, api_id in self.chats_business_map:
            if api_id == api_business_id:
                return admin_id
        if (
            self.app_env in DEV_ENVS
            and api_business_id == self.chats_fallback_business_id
            and len(business_ids) == 1
        ):
            return business_ids[0]
        return None

    @property
    def effective_session_secret(self) -> str:
        """SESSION_SECRET, or a fixed development-only fallback."""
        # A fixed fallback keeps local development friction-free; validate() blocks it elsewhere.
        return self.session_secret or "dev-only-insecure-session-secret-change-me"
