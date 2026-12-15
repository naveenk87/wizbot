"""Database models: a business (tenant), its admin users, and their login sessions.

Purpose:
    The admin app's tables. Every later admin feature scopes its data by business_id.

How it is used:
    wizbot_admin.auth reads and writes them; wizbot_admin.main.create_app creates the tables on
    start-up (Base.metadata.create_all) until the admin app moves to Alembic migrations.

Contents:
    utcnow(), new_id(): column defaults (aware UTC now, UUID4 string).
    Base: the declarative base for these models.
    Business: a tenant.
    AdminUser: a person who signs in to a business's admin, with an Argon2id password hash.
    AdminSession: a server-side session; only the HMAC of the cookie token is stored.
    KnowledgeItem: one piece of knowledge a business added (WIZ-6), waiting for or done by the
    ingestion pipeline (WIZ-5).
    KnowledgeQuestion: one question answered from the knowledge, from the Ask page or (later)
    WhatsApp, with what was retrieved, the answer and its rating (WIZ-34).
    LLMCall: one chat model call, with the exact prompt, the raw reply, tokens, latency and
    status, for the LLM call log page (WIZ-41).
    add_missing_columns(engine): adds columns newer than an existing table (create_all doesn't).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, deferred, mapped_column, relationship


def utcnow() -> datetime:
    """The current time as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def new_id() -> str:
    """A new random UUID4, as a string primary key."""
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    """Declarative base for the admin app's models."""


class Business(Base):
    """A tenant. Every later admin feature scopes its data by business_id."""

    __tablename__ = "businesses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # The welcome line of the first reply to a new enquirer (WIZ-42, wizbot_admin.greeting):
    # NULL uses REPLY_GREETING, "" turns it off.
    greeting: Mapped[str | None] = mapped_column(String(300), nullable=True, default=None)

    users: Mapped[list[AdminUser]] = relationship(back_populates="business")


class AdminUser(Base):
    """A person who signs in to a business's admin. Email is unique across businesses."""

    __tablename__ = "admin_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    # Argon2id hash only; the plain password is never stored.
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(32), default="owner")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    business: Mapped[Business] = relationship(back_populates="users")


class AdminSession(Base):
    """Server-side session. The cookie holds a random token; only its HMAC is stored here,
    so deleting the row on log-out makes the old cookie useless."""

    __tablename__ = "admin_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    user: Mapped[AdminUser] = relationship()


class KnowledgeItem(Base):
    """Knowledge a business added: pasted text, an uploaded file or a URL (WIZ-6).

    The admin stores the content and status; the ingestion pipeline (WIZ-5) reads the content,
    chunks and embeds it, and sets status to processing, then ready (with chunk_count) or
    failed (with error). The content columns are deferred so listing items doesn't load them.
    """

    __tablename__ = "knowledge_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))  # text | file | url
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|processing|ready|failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunk_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str | None] = deferred(mapped_column(Text, nullable=True))
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_data: Mapped[bytes | None] = deferred(mapped_column(LargeBinary, nullable=True))
    # Bumped by every saved edit (WIZ-61). An ingestion run remembers the version it read and
    # drops its chunks if the item was edited meanwhile, so an old run never wins.
    content_version: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KnowledgeQuestion(Base):
    """One question answered from a business's knowledge (WIZ-34), kept to tune answers later.

    `source` is "admin" for the Ask page; WhatsApp replies (WIZ-12) log here with "whatsapp".
    `chunks` is a JSON list of what was sent to the model: chunk_id, item_id, title, heading,
    page, score, text, and whether the answer cited it. `rating` is null, "up" or "down".
    """

    __tablename__ = "knowledge_questions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    admin_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(16), default="admin")  # admin | whatsapp
    question: Mapped[str] = mapped_column(Text)
    # answered | no_answer | nothing_relevant | timeout | unavailable
    status: Mapped[str] = mapped_column(String(32))
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunks: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    model_task: Mapped[str] = mapped_column(String(64), default="answer")
    top_k: Mapped[int] = mapped_column(Integer)
    min_score: Mapped[float] = mapped_column(Float)
    # Best retrieval score when every chunk fell under min_score (helps tune the cutoff).
    best_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Chat history (WIZ-36): turns sent with the question (null before WIZ-36), and the text the
    # knowledge was searched with. The history text itself is never stored here, in
    # application logs or in the webhook log; only the LLM call log (llm_calls, WIZ-41) keeps
    # the full prompt, for LLM_CALL_LOG_RETENTION_DAYS.
    history_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retrieval_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The customer stage the answer was written for (WIZ-39); null for no stage.
    stage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Whether the answer prompt had a <customer> summary block (WIZ-38). Only the flag: the
    # summary text is personal data and never stored here, in application logs or in the
    # webhook log; only the LLM call log (llm_calls, WIZ-41) keeps the full prompt, for
    # LLM_CALL_LOG_RETENTION_DAYS.
    customer_summary_used: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # The availability check sent with the question (WIZ-47): dates, unit names, data age;
    # never guest text. Null when the question wasn't about availability.
    availability: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    rating: Mapped[str | None] = mapped_column(String(8), nullable=True)  # up | down
    # The model call that wrote this answer, in the LLM call log (WIZ-41); null when the model
    # wasn't called, the log is off, or the call has passed its retention. No foreign key, so
    # purging old calls never touches questions.
    llm_call_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class LLMCall(Base):
    """One chat model call (WIZ-41): exactly what was sent, what came back, and how it went.

    Written by wizbot_admin.llm_log.LLMCallRecorder from the model wrapper (ai/llm.py), read by
    the LLM call log page. It holds the full prompt, so customer messages, chat history and
    the WIZ-38 customer summary are in request_messages: this table is the one deliberate place
    they are kept, behind LLM_LOG_ADMIN_EMAILS, business scoping and
    LLM_CALL_LOG_RETENTION_DAYS (14 by default). With LLM_CALL_LOG_STORE_TEXT false the text
    columns (and preview) stay null and only metadata is kept. The text columns are deferred
    so the list never loads them.
    """

    __tablename__ = "llm_calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    business_id: Mapped[str | None] = mapped_column(
        ForeignKey("businesses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    admin_user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)  # ask | auto_reply | ...
    model_task: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(200))
    response_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    request_messages: Mapped[list | None] = deferred(mapped_column(JSON, nullable=True))
    request_params: Mapped[dict] = mapped_column(JSON, default=dict)
    response_text: Mapped[str | None] = deferred(mapped_column(Text, nullable=True))
    # The last customer/human message, cut short, for the list (null without stored text).
    preview: Mapped[str | None] = mapped_column(String(200), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), index=True)  # ok | max_tokens | error | timeout | late
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    contact_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    knowledge_question_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    request_chars: Mapped[int] = mapped_column(Integer, default=0)
    response_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text_stored: Mapped[bool] = mapped_column(Boolean, default=True)
    text_truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    # WIZ-66: for a "retry" call, the call it resent from the LLM call page.
    retry_of: Mapped[str | None] = mapped_column(String(36), nullable=True)


# Columns added to existing tables after they first shipped. create_all only creates missing
# tables, so until the admin app has Alembic migrations, start-up adds these if they're absent.
ADDED_COLUMNS = {
    "businesses": {"greeting": "VARCHAR(300)"},  # WIZ-42
    "knowledge_items": {"content_version": "INTEGER"},  # WIZ-61
    "knowledge_questions": {  # WIZ-36
        "history_count": "INTEGER",
        "retrieval_query": "TEXT",
        "stage": "VARCHAR(16)",  # WIZ-39
        "customer_summary_used": "BOOLEAN",  # WIZ-38
        "llm_call_id": "VARCHAR(36)",  # WIZ-41
        "availability": "JSON",  # WIZ-47
    },
    "llm_calls": {"retry_of": "VARCHAR(36)"},  # WIZ-66
}


def add_missing_columns(engine: Engine) -> list[str]:
    """Add any ADDED_COLUMNS an existing table lacks (nullable, so it's safe); returns them."""
    added = []
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in ADDED_COLUMNS.items():
            if not inspector.has_table(table):
                continue
            present = {c["name"] for c in inspector.get_columns(table)}
            for name, sql_type in columns.items():
                if name not in present:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
                    added.append(f"{table}.{name}")
    return added
