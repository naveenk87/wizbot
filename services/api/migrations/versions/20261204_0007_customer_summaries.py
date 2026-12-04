"""Customer summaries (WIZ-38).

Purpose:
    customer_summaries holds one short, structured summary per contact of what the customer
    has told the business (name, travelling from, stay as mentioned, party, special
    requests...), as JSON, with which message it was summarised through, when, by which
    model, and which fields an admin corrected. It links to contacts through
    (business_id, contact_id) with ON DELETE CASCADE, so the summary goes with the contact.

How it is used:
    Applied by `alembic upgrade head`, after WIZ-39's 0006. It mirrors CustomerSummary in
    app.models.customer_summary; change them together.

Contents:
    upgrade(): create customer_summaries.
    downgrade(): drop it again.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "customer_summaries",
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column(
            "data",
            _json(),
            nullable=False,
            comment="The summary fields: what the customer said, not a booking.",
        ),
        sa.Column(
            "summarised_through_message_id",
            sa.Uuid(),
            nullable=True,
            comment="The newest message the summary has read; later messages are new.",
        ),
        sa.Column("summarised_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("model", sa.String(128), nullable=True, comment="The model that wrote it."),
        sa.Column(
            "admin_edited_fields",
            _json(),
            nullable=False,
            comment="Fields an admin corrected; the summariser keeps them.",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("contact_id", name="pk_customer_summaries"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_summaries_business_contact_contacts",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_customer_summaries_business_id", "customer_summaries", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_customer_summaries_business_id", table_name="customer_summaries")
    op.drop_table("customer_summaries")
