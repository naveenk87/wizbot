"""A short, structured summary of what each customer has told a business (WIZ-38).

Purpose:
    The useful facts about a WhatsApp customer (the name they gave, where they're travelling
    from, the dates they mentioned, who is coming, special requests) are scattered across many
    messages. The admin's summariser (apps/admin wizbot_admin.customer_summary) keeps them in
    one small record per contact, which the Chats page shows and the answer prompt uses.

    `data` holds the fields as JSON (see app.schemas.customer_summaries.SummaryData for their
    shape and size caps): each value is what the customer said, never a confirmed booking.
    `admin_edited_fields` lists the fields an admin corrected; the summariser never overwrites
    them, and the PUT route keeps them as they are.

    The summary is personal data: it links to the contact through (business_id, contact_id)
    with ON DELETE CASCADE, so it goes with the contact, and the daily retention clean-up in
    app.services.customer_summaries deletes it a while after the customer was last seen.

How it is used:
    Read and written by app.services.customer_summaries; re-exported from app.models.
    Migration 0007 creates the table; change the two together.

Contents:
    CustomerSummary: one contact's summary.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH

# JSONB on Postgres; plain JSON elsewhere (the SQLite unit tests).
SummaryJSON = JSON().with_variant(JSONB(), "postgresql")


class CustomerSummary(Base):
    """What one contact has told the business about themselves and their stay."""

    __tablename__ = "customer_summaries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_summaries_business_contact_contacts",
            ondelete="CASCADE",
        ),
        Index("ix_customer_summaries_business_id", "business_id"),
    )

    contact_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    data: Mapped[dict[str, Any]] = mapped_column(
        SummaryJSON, comment="The summary fields: what the customer said, not a booking."
    )
    summarised_through_message_id: Mapped[uuid.UUID | None] = mapped_column(
        comment="The newest message the summary has read; later messages are new."
    )
    summarised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    model: Mapped[str | None] = mapped_column(String(128), comment="The model that wrote it.")
    admin_edited_fields: Mapped[list[str]] = mapped_column(
        SummaryJSON, comment="Fields an admin corrected; the summariser keeps them."
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
