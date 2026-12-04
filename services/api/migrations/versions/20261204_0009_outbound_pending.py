"""Outbound messages are saved before they are sent (WIZ-12, the save-first part of WIZ-28).

Purpose:
    The send service inserts the outbound message, with its text, before it calls the Graph
    API, and only learns the wamid from the API's answer. So messages.wa_message_id becomes
    nullable (still unique: Postgres and SQLite allow many NULLs in a unique column) and the
    status CHECK gains "pending".

How it is used:
    Applied by `alembic upgrade head`, after WIZ-40's 0008. It mirrors app.models.messaging's
    Message.wa_message_id and MessageStatus; change them together. Batch mode recreates the
    table on SQLite (the unit tests), which can't alter a column or a CHECK in place.

Contents:
    upgrade(): make wa_message_id nullable, allow status "pending".
    downgrade(): delete outbound rows without a wamid (pending or failed before the API gave
        one), then restore NOT NULL and the old CHECK.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATUSES = ("received", "sent", "delivered", "read", "failed")
NEW_STATUSES = ("received", "pending", "sent", "delivered", "read", "failed")
OLD_COMMENT = "Meta's message ID (wamid...). Repeat deliveries match."
NEW_COMMENT = (
    "Meta's message ID (wamid...). Repeat deliveries match. Null on an outbound message "
    "until the Graph API answers, and on one whose send failed."
)


def _check(values: Sequence[str]) -> str:
    return "status IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_constraint(op.f("ck_messages_status"), type_="check")
        batch.create_check_constraint(op.f("ck_messages_status"), _check(NEW_STATUSES))
        batch.alter_column(
            "wa_message_id",
            existing_type=sa.String(256),
            nullable=True,
            comment=NEW_COMMENT,
            existing_comment=OLD_COMMENT,
        )


def downgrade() -> None:
    op.execute("DELETE FROM messages WHERE wa_message_id IS NULL")
    op.execute("UPDATE messages SET status = 'failed' WHERE status = 'pending'")
    with op.batch_alter_table("messages") as batch:
        batch.drop_constraint(op.f("ck_messages_status"), type_="check")
        batch.create_check_constraint(op.f("ck_messages_status"), _check(OLD_STATUSES))
        batch.alter_column(
            "wa_message_id",
            existing_type=sa.String(256),
            nullable=False,
            comment=OLD_COMMENT,
            existing_comment=NEW_COMMENT,
        )
