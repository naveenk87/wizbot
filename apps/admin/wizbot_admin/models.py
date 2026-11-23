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
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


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

    users: Mapped[list["AdminUser"]] = relationship(back_populates="business")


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
