"""The guest's details for the current enquiry, stored against the chat (WIZ-75).

Purpose:
    Naveen (2026-12-16): the details the bot acts on (the guest's name, check-in and
    check-out dates, nights, adults, children, total people, the rooms they chose and their
    special requests) are kept as structured fields in the database, one row per contact, not
    inside the LLM-written customer summary. The admin reads them from the guest's messages on
    every auto-reply, before answering (latest value wins), and every reply's system prompt
    gets them as a fixed Guest details section. An admin can correct them on the Chats panel;
    a corrected field is listed in admin_edited_fields and never overwritten by a reply.

    Each value is what the guest said, not a confirmed booking. The row is personal data: it
    links to the contact through (business_id, contact_id) with ON DELETE CASCADE, so it goes
    with the contact (RESET CHAT), and the customer summary's daily retention clean-up
    (app.services.customer_summaries.purge_expired) deletes it with the summary.

How it is used:
    Read and written by app.services.guest_details; re-exported from app.models.
    Migration 0014 creates the table; change the two together.

Contents:
    GuestDetails: one contact's details.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import JSON, Date, DateTime, ForeignKeyConstraint, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH

# JSONB on Postgres; plain JSON elsewhere (the SQLite unit tests).
DetailsJSON = JSON().with_variant(JSONB(), "postgresql")


class GuestDetails(Base):
    """The details one contact gave for their stay; every value optional."""

    __tablename__ = "guest_details"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_guest_details_business_contact_contacts",
            ondelete="CASCADE",
        ),
        Index("ix_guest_details_business_id", "business_id"),
    )

    contact_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    name: Mapped[str | None] = mapped_column(String(200), comment="The name the guest gave.")
    check_in: Mapped[date | None] = mapped_column(Date)
    check_out: Mapped[date | None] = mapped_column(Date)
    nights: Mapped[int | None] = mapped_column(Integer)
    adults: Mapped[int | None] = mapped_column(Integer)
    children: Mapped[int | None] = mapped_column(Integer)
    party_size: Mapped[int | None] = mapped_column(
        Integer, comment="Total people, when the guest gave only that."
    )
    selected_rooms: Mapped[list[str]] = mapped_column(
        DetailsJSON, comment="The rooms the guest chose, by our room names."
    )
    special_requests: Mapped[list[str]] = mapped_column(DetailsJSON)
    admin_edited_fields: Mapped[list[str]] = mapped_column(
        DetailsJSON, comment="Fields an admin corrected; replies never overwrite them."
    )
    updated_through_message_id: Mapped[uuid.UUID | None] = mapped_column(
        comment="The newest guest message a reply read them from."
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
