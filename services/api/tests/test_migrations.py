"""Unit test for the Alembic migrations.

Purpose:
    Catches a migration that can't be applied or can't be undone.

How it is used:
    Run with `make test` from services/api (it reads alembic.ini there). Uses a throwaway SQLite
    file; tests/api runs the migrations on Postgres.

Contents:
    `alembic upgrade head` and then `downgrade base` both run on an empty database.
"""

from alembic import command
from alembic.config import Config


def test_alembic_upgrade_and_downgrade_run_on_empty_database(tmp_path):
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
