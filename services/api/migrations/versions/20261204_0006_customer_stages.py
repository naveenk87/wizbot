"""Customer stages and their history (WIZ-39).

Purpose:
    customer_stages holds each contact's current stage (enquirer, booked, staying, past) with
    the business's confirmed check-in and check-out dates; no row means enquirer.
    customer_stage_events records every change with its source (admin, schedule, booking).
    Both link to contacts through (business_id, contact_id) with ON DELETE CASCADE, so a
    contact's stage and history go with it.

How it is used:
    Applied by `alembic upgrade head`, after WIZ-10's 0005. It mirrors CustomerStage and
    CustomerStageEvent in app.models.customer_stage; change them together.

Contents:
    upgrade(): create customer_stages and customer_stage_events.
    downgrade(): drop them again.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAGES = ("enquirer", "booked", "staying", "past")
SOURCES = ("admin", "schedule", "booking")


def _enum(name: str, values: Sequence[str]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=16)


def upgrade() -> None:
    op.create_table(
        "customer_stages",
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("stage", _enum("stage", STAGES), nullable=False),
        sa.Column(
            "check_in",
            sa.Date(),
            nullable=True,
            comment="Confirmed check-in date (the business's, not what the customer said).",
        ),
        sa.Column("check_out", sa.Date(), nullable=True, comment="Confirmed check-out date."),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "changed_by",
            sa.String(64),
            nullable=True,
            comment="The admin user who last changed it; null for the schedule.",
        ),
        sa.Column("source", _enum("source", SOURCES), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("contact_id", name="pk_customer_stages"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_stages_business_contact_contacts",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_customer_stages_stage", "customer_stages", ["stage"])

    op.create_table(
        "customer_stage_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("from_stage", _enum("from_stage", STAGES), nullable=False),
        sa.Column("to_stage", _enum("to_stage", STAGES), nullable=False),
        sa.Column("source", _enum("source", SOURCES), nullable=False),
        sa.Column("changed_by", sa.String(64), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_customer_stage_events"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_stage_events_business_contact_contacts",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_customer_stage_events_business_id_contact_id_at",
        "customer_stage_events",
        ["business_id", "contact_id", "at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_customer_stage_events_business_id_contact_id_at", table_name="customer_stage_events"
    )
    op.drop_table("customer_stage_events")
    op.drop_index("ix_customer_stages_stage", table_name="customer_stages")
    op.drop_table("customer_stages")
