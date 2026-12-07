"""An admin can clear a conversation's AI history (WIZ-43).

Purpose:
    conversations.history_cleared_at is the cutoff for the chat history sent to the answer
    prompt: app.services.chat_history.recent_history only returns messages sent after it, and
    the auto-reply worker's first_reply only counts replies after it. Stored messages are kept.
    history_cleared_by records who cleared it.

How it is used:
    Applied by `alembic upgrade head`, after WIZ-12's 0009. It mirrors
    app.models.messaging.Conversation; change them together.

Contents:
    upgrade(): add the two nullable columns.
    downgrade(): drop them.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.add_column(
            sa.Column(
                "history_cleared_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment=(
                    "An admin cleared the AI history at this time (WIZ-43): chat history for "
                    "the answer prompt only includes messages sent after it. Messages are kept."
                ),
            )
        )
        batch.add_column(
            sa.Column(
                "history_cleared_by",
                sa.String(64),
                nullable=True,
                comment="Who cleared the AI history (WIZ-43).",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("history_cleared_by")
        batch.drop_column("history_cleared_at")
