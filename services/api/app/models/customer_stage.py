"""Where each customer is in their journey with a business: their stage (WIZ-39).

Purpose:
    A customer (a WhatsApp contact) is an enquirer until the business says otherwise. The
    admin sets the stage on the Chats page, with confirmed check-in and check-out dates for a
    booked or staying guest, and an hourly job moves booked -> staying -> past by those dates.
    Neither the customer nor the model can change it: nothing in the answer path writes here.
    The admin's answer prompt (apps/admin ai/stages/<stage>.yaml) is picked by this stage.

    No row means "enquirer", so new contacts need no write. Every change appends a
    CustomerStageEvent with its source (admin, schedule; later booking), so a booking or
    payment integration can drive stages later without a schema change.

    Stage and booked dates are personal data: both tables link to the contact through
    (business_id, contact_id) with ON DELETE CASCADE, so they go with the contact.

How it is used:
    Read and written by app.services.customer_stages; re-exported from app.models. Migration
    0006 creates the tables; change the two together.

Contents:
    CustomerStageKey: the four stage keys. STAGE_LABELS: their display labels (one place).
    StageSource: who changed a stage.
    CustomerStage: the current stage of one contact.
    CustomerStageEvent: one change of stage, append-only.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    Date,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    Index,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH


class CustomerStageKey(StrEnum):
    """The stages, in journey order. The keys are stable; labels live in STAGE_LABELS."""

    ENQUIRER = "enquirer"
    BOOKED = "booked"
    STAYING = "staying"
    PAST = "past"


# Display labels, used by GET .../stage. Renaming a stage is a change here (and the admin's
# wizbot_admin.stages.STAGE_LABELS); the keys stay the same.
STAGE_LABELS: dict[CustomerStageKey, str] = {
    CustomerStageKey.ENQUIRER: "Enquirer",
    CustomerStageKey.BOOKED: "Booked guest",
    CustomerStageKey.STAYING: "Current occupant",
    CustomerStageKey.PAST: "Past guest",
}

DEFAULT_STAGE = CustomerStageKey.ENQUIRER


class StageSource(StrEnum):
    """Who changed a stage: the admin, the date job, or (later) a booking integration."""

    ADMIN = "admin"
    SCHEDULE = "schedule"
    BOOKING = "booking"


def _enum(enum: type[StrEnum], name: str) -> Enum:
    # A checked VARCHAR, like app.models.messaging, so adding a value is a plain migration.
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=16,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class CustomerStage(Base):
    """The current stage of one contact, and the business's confirmed stay dates."""

    __tablename__ = "customer_stages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_stages_business_contact_contacts",
            ondelete="CASCADE",
        ),
        Index("ix_customer_stages_stage", "stage"),
    )

    contact_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    stage: Mapped[CustomerStageKey] = mapped_column(_enum(CustomerStageKey, "stage"))
    check_in: Mapped[date | None] = mapped_column(
        Date, comment="Confirmed check-in date (the business's, not what the customer said)."
    )
    check_out: Mapped[date | None] = mapped_column(Date, comment="Confirmed check-out date.")
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    changed_by: Mapped[str | None] = mapped_column(
        String(64), comment="The admin user who last changed it; null for the schedule."
    )
    source: Mapped[StageSource] = mapped_column(_enum(StageSource, "source"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CustomerStageEvent(Base):
    """One change of a contact's stage, kept so the business can see when and how it changed."""

    __tablename__ = "customer_stage_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_customer_stage_events_business_contact_contacts",
            ondelete="CASCADE",
        ),
        Index(
            "ix_customer_stage_events_business_id_contact_id_at", "business_id", "contact_id", "at"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    contact_id: Mapped[uuid.UUID]
    from_stage: Mapped[CustomerStageKey] = mapped_column(_enum(CustomerStageKey, "from_stage"))
    to_stage: Mapped[CustomerStageKey] = mapped_column(_enum(CustomerStageKey, "to_stage"))
    source: Mapped[StageSource] = mapped_column(_enum(StageSource, "source"))
    changed_by: Mapped[str | None] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
