"""Baseline: empty schema. Later tickets add tables on top of this revision.

Purpose:
    The first revision, so every later migration has a parent and a new database can be
    upgraded from nothing.

How it is used:
    Applied by `alembic upgrade head` before 0002.

Contents:
    upgrade(), downgrade(): no-ops.

Revision ID: 0001
Revises:
Create Date: 2026-11-20
"""

from collections.abc import Sequence

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No schema change."""
    pass


def downgrade() -> None:
    """No schema change."""
    pass
