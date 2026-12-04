"""Request and response bodies of the customer stage API (WIZ-39).

Purpose:
    The JSON shapes for GET and PUT /v1/contacts/{contact_id}/stage and the stage history.
    Stage keys are stable (enquirer, booked, staying, past); `label` is display text from
    app.models.customer_stage.STAGE_LABELS.

How it is used:
    app.api.customer_stages returns these as response_model and validates StageIn bodies.

Contents:
    StageOut: a contact's current stage. StageIn: the PUT body (check_out >= check_in).
    StageEventOut, StageEventPage: the history, newest first.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.customer_stage import STAGE_LABELS, CustomerStageEvent, CustomerStageKey
from app.schemas.conversations import utc
from app.services.customer_stages import StageView


class StageOut(BaseModel):
    """A contact's stage. `enquirer` with nulls when the business never set one."""

    stage: CustomerStageKey
    label: str = Field(description="Display label, such as 'Booked guest'.")
    check_in: date | None = Field(description="Confirmed check-in date, if set.")
    check_out: date | None = Field(description="Confirmed check-out date, if set.")
    changed_at: datetime | None = Field(description="When it last changed; null if never set.")
    changed_by: str | None = Field(description="The admin user id that changed it, if any.")
    source: Literal["admin", "schedule", "booking"] | None = Field(
        description="What made the last change; null if never set."
    )

    @classmethod
    def from_view(cls, view: StageView) -> StageOut:
        """Build from a StageView."""
        return cls(
            stage=view.stage,
            label=view.label,
            check_in=view.check_in,
            check_out=view.check_out,
            changed_at=utc(view.changed_at) if view.changed_at else None,
            changed_by=view.changed_by,
            source=view.source.value if view.source else None,
        )


class StageIn(BaseModel):
    """PUT body: the new stage and the business's confirmed dates (null clears a date)."""

    model_config = ConfigDict(extra="forbid")

    stage: CustomerStageKey
    check_in: date | None = None
    check_out: date | None = None
    changed_by: str | None = Field(
        default=None, max_length=64, description="The admin user making the change."
    )
    source: Literal["admin", "booking"] = Field(
        default="admin", description="admin (the Chats page) or booking (an integration)."
    )

    @model_validator(mode="after")
    def _dates_in_order(self) -> StageIn:
        if self.check_in and self.check_out and self.check_out < self.check_in:
            raise ValueError("check_out must be on or after check_in")
        return self


class StageEventOut(BaseModel):
    """One change of stage."""

    id: uuid.UUID
    from_stage: CustomerStageKey
    to_stage: CustomerStageKey
    to_label: str
    source: Literal["admin", "schedule", "booking"]
    changed_by: str | None
    at: datetime

    @classmethod
    def from_row(cls, row: CustomerStageEvent) -> StageEventOut:
        """Build from an event row."""
        return cls(
            id=row.id,
            from_stage=row.from_stage,
            to_stage=row.to_stage,
            to_label=STAGE_LABELS[CustomerStageKey(row.to_stage)],
            source=row.source.value,
            changed_by=row.changed_by,
            at=utc(row.at),
        )


class StageEventPage(BaseModel):
    """A contact's stage changes, newest first."""

    items: list[StageEventOut]
