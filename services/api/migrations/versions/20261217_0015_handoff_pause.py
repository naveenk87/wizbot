"""Why and when a chat's auto-replies were paused, and the handoff reply kind (WIZ-77).

Purpose:
    A customer who asks for a person, or is rude, agitated or unhappy with the bot's answer,
    gets the handoff text and the chat is paused; a team member replying from the WhatsApp
    Business app pauses it too. conversations.auto_reply_paused_reason/at say why and when, for
    the Chats page, and reply_jobs.reply_kind gains "handoff".

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.messaging.Conversation and
    app.models.auto_reply.ReplyKind; change them together.

Contents:
    upgrade(): add the two columns, mark chats paused before this as paused by an admin, and
        allow reply_kind "handoff".
    downgrade(): turn handoff jobs back into fallback ones and drop the columns.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KINDS = ("answer", "fallback")
NEW_KINDS = ("answer", "fallback", "handoff")
OLD_COMMENT = "What was sent: answer or fallback."
NEW_COMMENT = "What was sent: answer, fallback or handoff."


def _check(values: Sequence[str]) -> str:
    return "reply_kind IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.add_column(
            sa.Column(
                "auto_reply_paused_reason",
                sa.String(64),
                nullable=True,
                comment=(
                    "Why auto-replies are paused (WIZ-77): handoff:<reason>, team_replied or "
                    "admin. Null when not paused."
                ),
            )
        )
        batch.add_column(
            sa.Column(
                "auto_reply_paused_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment="When auto-replies were paused (WIZ-77).",
            )
        )
    # Before WIZ-77 only an admin could pause a chat.
    op.execute(
        "UPDATE conversations SET auto_reply_paused_reason = 'admin' WHERE auto_reply_paused"
    )
    with op.batch_alter_table("reply_jobs") as batch:
        batch.drop_constraint(op.f("ck_reply_jobs_reply_kind"), type_="check")
        batch.create_check_constraint(op.f("ck_reply_jobs_reply_kind"), _check(NEW_KINDS))
        batch.alter_column(
            "reply_kind",
            existing_type=sa.String(16),
            existing_nullable=True,
            comment=NEW_COMMENT,
            existing_comment=OLD_COMMENT,
        )


def downgrade() -> None:
    op.execute("UPDATE reply_jobs SET reply_kind = 'fallback' WHERE reply_kind = 'handoff'")
    with op.batch_alter_table("reply_jobs") as batch:
        batch.drop_constraint(op.f("ck_reply_jobs_reply_kind"), type_="check")
        batch.create_check_constraint(op.f("ck_reply_jobs_reply_kind"), _check(OLD_KINDS))
        batch.alter_column(
            "reply_kind",
            existing_type=sa.String(16),
            existing_nullable=True,
            comment=OLD_COMMENT,
            existing_comment=NEW_COMMENT,
        )
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("auto_reply_paused_at")
        batch.drop_column("auto_reply_paused_reason")
