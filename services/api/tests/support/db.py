"""The disposable Postgres test database: reset, migrate and clean between tests.

These run synchronously over psycopg, outside any event loop, because Alembic's env.py runs its
own asyncio loop.

How it is used:
    tests/api/conftest.py calls check_reachable() and reset_and_migrate() once per session and
    truncate_all_tables() before each test. tests/api/test_clean_database.py uses libpq_url().

Contents:
    libpq_url(database_url): the SQLAlchemy URL as a plain postgresql:// URL for psycopg.
    check_reachable(database_url): fail fast, with a hint, when the database is down.
    reset_and_migrate(database_url): drop the public schema, then `alembic upgrade head`.
    truncate_all_tables(database_url): empty every table but alembic_version.
"""

from __future__ import annotations

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy.engine import make_url

KEEP_TABLES = {"alembic_version"}


def libpq_url(database_url: str) -> str:
    """postgresql+psycopg://... as a plain postgresql:// URL that psycopg.connect accepts."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def check_reachable(database_url: str) -> None:
    """Raise a RuntimeError saying how to start the database if it can't be reached."""
    try:
        with psycopg.connect(libpq_url(database_url), connect_timeout=5):
            pass
    except psycopg.OperationalError as exc:
        raise RuntimeError(
            f"Can't reach the API test database at "
            f"{make_url(database_url).render_as_string(hide_password=True)}. "
            "Run `make test-api`, which starts it, or `make test-db`.\n"
            f"{exc}"
        ) from exc


def reset_and_migrate(database_url: str) -> None:
    """Drop everything in the public schema, then `alembic upgrade head`.

    Starting from an empty schema means a reused database never carries tables or data from an
    older branch or an earlier run.
    """
    with psycopg.connect(libpq_url(database_url), autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def truncate_all_tables(database_url: str) -> None:
    """Empty every table in the public schema except Alembic's, and reset sequences."""
    with psycopg.connect(libpq_url(database_url), autocommit=True) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
        tables = [name for (name,) in rows if name not in KEEP_TABLES]
        if tables:
            conn.execute(
                sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
                    sql.SQL(", ").join(sql.Identifier("public", t) for t in tables)
                )
            )
