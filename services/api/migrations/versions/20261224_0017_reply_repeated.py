"""reply_jobs.skip_reason: repeated (WIZ-80)

Purpose:
    A reply with the same text as our last message in the chat is not sent; the job is
    skipped with the reason "repeated".

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.auto_reply.SkipReason; change
    them together.

Contents:
    upgrade(): allow the reason.
    downgrade(): turn repeated into fallback_cooldown and disallow it.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_REASONS = (
    "disabled",
    "paused",
    "unsupported_type",
    "stale",
    "superseded",
    "rate_limited",
    "fallback_cooldown",
)
NEW_REASONS = (*OLD_REASONS, "repeated")


def _set_reasons(values: Sequence[str]) -> None:
    listed = ", ".join(f"'{v}'" for v in values)
    with op.batch_alter_table("reply_jobs") as batch:
        batch.drop_constraint(op.f("ck_reply_jobs_skip_reason"), type_="check")
        batch.create_check_constraint(
            op.f("ck_reply_jobs_skip_reason"), f"skip_reason IN ({listed})"
        )


def upgrade() -> None:
    _set_reasons(NEW_REASONS)


def downgrade() -> None:
    op.execute(
        "UPDATE reply_jobs SET skip_reason = 'fallback_cooldown' WHERE skip_reason = 'repeated'"
    )
    _set_reasons(OLD_REASONS)
