"""API test: the Alembic migrations and the SQLAlchemy models describe the same schema.

Purpose:
    Catches a model change without a migration, or a migration that drifts from its model
    (for example the column comments WIZ-24 added only to its migration).

How it is used:
    Run with `make test-api`; it needs Postgres because SQLite can't compare comments.

Contents:
    `alembic check` against the migrated test database finds nothing to generate.
"""

from alembic import command
from alembic.config import Config


def test_alembic_check_finds_no_differences(test_database_url):
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", test_database_url)
    command.check(cfg)
