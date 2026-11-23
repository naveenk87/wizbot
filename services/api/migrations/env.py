"""Alembic environment, running migrations through the async engine.

Purpose:
    Tells Alembic which database to migrate and which models to compare against
    (app.models.Base.metadata), and runs the migrations over an async connection.

How it is used:
    Alembic loads it for every command: `make migrate` (upgrade head), `make migration`
    (autogenerate), the Docker entrypoint, and the tests (tests/test_migrations.py and
    tests.support.db), which pass their database URL as sqlalchemy.url.

Contents:
    database_url(): the URL to migrate: -x url=..., then sqlalchemy.url, then DATABASE_URL.
    run_migrations_offline(): emit the SQL without connecting (alembic --sql).
    do_run_migrations(connection): run the migrations on one connection.
    run_migrations_online(): connect through the async engine and run them.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings
from app.models import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """Compare only the API's own tables. The admin app shares the database in docker compose
    and creates its tables (businesses, admin_users, admin_sessions) itself, so autogenerate
    and `alembic check` must not try to drop them."""
    return type_ != "table" or name in target_metadata.tables


def database_url() -> str:
    """The database to migrate."""
    # An explicit -x url=... or sqlalchemy.url wins (used by tests); otherwise DATABASE_URL.
    url: str | None = context.get_x_argument(as_dictionary=True).get(
        "url"
    ) or config.get_main_option("sqlalchemy.url")
    return url or get_settings().database_url


def run_migrations_offline() -> None:
    """Configure Alembic with just a URL and emit the migration SQL (alembic --sql)."""
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        include_name=include_name,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run the migrations on an open sync connection (called through run_sync)."""
    context.configure(
        connection=connection, target_metadata=target_metadata, include_name=include_name
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run the migrations against the database through an async engine."""
    engine = create_async_engine(database_url())
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
