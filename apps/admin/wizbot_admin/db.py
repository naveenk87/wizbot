"""Database engines for the admin app.

Purpose:
    Builds the SQLAlchemy engines the admin uses: its own database and, when it is separate,
    the API's database for the webhook call log.

How it is used:
    main.create_app calls make_engine(url) for each database URL.

Contents:
    make_engine(url): a sync engine; in-memory SQLite shares one connection.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool


def make_engine(url: str) -> Engine:
    """A sync engine; SQLite in memory shares one connection so tests see one database."""
    engine_kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        engine_kwargs = {"connect_args": {"check_same_thread": False}}
        if url in {"sqlite://", "sqlite:///:memory:"}:
            engine_kwargs["poolclass"] = StaticPool
    return create_engine(url, **engine_kwargs)
