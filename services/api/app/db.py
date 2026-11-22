"""Async SQLAlchemy engine and session factory.

Purpose:
    Builds the database engine and session factory the app uses, and the per-request session
    dependency for routes.

How it is used:
    The lifespan in app.main calls make_engine() and make_sessionmaker() and stores the results
    on app.state.engine and app.state.sessionmaker. Routes take a session with
    `Depends(get_session)`; background work (app.services.message_store) uses the sessionmaker.

Contents:
    make_engine(database_url): an AsyncEngine that checks pooled connections before use.
    make_sessionmaker(engine): a session factory whose objects stay loaded after commit.
    get_session(request): FastAPI dependency yielding one AsyncSession per request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(database_url: str) -> AsyncEngine:
    """Create the async engine, with pre-ping so dropped connections are replaced."""
    return create_async_engine(database_url, pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create the session factory; expire_on_commit=False keeps objects usable after commit."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request."""
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with sessionmaker() as session:
        yield session
