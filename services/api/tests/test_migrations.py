from alembic import command
from alembic.config import Config


def test_alembic_upgrade_and_downgrade_run_on_empty_database(tmp_path):
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
