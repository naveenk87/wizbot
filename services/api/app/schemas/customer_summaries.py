"""Request and response bodies of the customer summary API (WIZ-38).

Purpose:
    The JSON shapes for GET, PUT, PATCH and DELETE /v1/contacts/{contact_id}/summary.
    SummaryData is the summary itself: every field optional, each value what the customer
    said (not a confirmed booking), with size caps (strings up to 200 characters, lists up
    to 10 items) so it can't grow without bound. The admin's wizbot_admin.customer_summary
    has the same fields and caps.

How it is used:
    app.api.customer_summaries validates bodies with these and returns SummaryOut.

Contents:
    MAX_TEXT, MAX_ITEMS, SUMMARY_FIELDS: the caps and the top-level field names.
    StayData, PartyData, SummaryData: the summary fields.
    SummaryOut: a stored summary with its meta. SummaryPut: the summariser's PUT body.
    SummaryPatch: an admin's corrections (only the fields it sets are changed).
    GuestDetails: what the admin's availability check read from the guest on one reply
        (WIZ-75), merged into the summary by SummaryStore.record_guest_details.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

MAX_TEXT = 200
MAX_ITEMS = 10
SUMMARY_FIELDS = (
    "name",
    "looking_for",
    "address",
    "travelling_from",
    "stay",
    "party",
    "special_requests",
    "other_details",
    "language",
    "selected_rooms",
)

Text = Annotated[str, Field(max_length=MAX_TEXT)]
TextList = Annotated[list[Text], Field(max_length=MAX_ITEMS)]


class StayData(BaseModel):
    """The stay as the customer mentioned it: free-text dates (no year is assumed), nights."""

    model_config = ConfigDict(extra="forbid")

    check_in: Text | None = None
    check_out: Text | None = None
    nights: Annotated[int, Field(ge=0, le=366)] | None = None
    # WIZ-75: the dates as the admin's availability check read them (real dates), set on the
    # reply path; the free-text check_in/check_out above are then the same dates, written out.
    check_in_date: date | None = None
    check_out_date: date | None = None


class PartyData(BaseModel):
    """Who is coming, as the customer said: adults, children and notes (ages, pets)."""

    model_config = ConfigDict(extra="forbid")

    adults: Annotated[int, Field(ge=0, le=100)] | None = None
    children: Annotated[int, Field(ge=0, le=100)] | None = None
    notes: Text | None = None


class SummaryData(BaseModel):
    """What the customer has told the business. Every field is optional."""

    model_config = ConfigDict(extra="forbid")

    name: Text | None = Field(default=None, description="The name the customer gave.")
    looking_for: Text | None = Field(
        default=None, description="What they want (a room, an event...), in their words (WIZ-42)."
    )
    address: Text | None = None
    travelling_from: Text | None = Field(
        default=None, description="Where they're coming from, only if they said so."
    )
    stay: StayData | None = None
    party: PartyData | None = None
    special_requests: TextList = Field(default_factory=list)
    other_details: TextList = Field(default_factory=list)
    language: Text | None = None
    selected_rooms: TextList = Field(
        default_factory=list,
        description="The rooms the guest chose, by our room names (WIZ-75).",
    )


class SummaryOut(BaseModel):
    """A stored summary and how it was made."""

    data: SummaryData
    summarised_through_message_id: uuid.UUID | None = Field(
        description="The newest message the summary has read."
    )
    summarised_at: datetime | None
    model: str | None
    admin_edited_fields: list[str] = Field(
        description="Fields an admin corrected; the summariser never overwrites them."
    )
    created_at: datetime
    updated_at: datetime


class SummaryPut(BaseModel):
    """PUT body: a summary the summariser generated. Admin-edited fields are kept as stored."""

    model_config = ConfigDict(extra="forbid")

    data: SummaryData
    summarised_through_message_id: uuid.UUID | None = None
    summarised_at: datetime | None = Field(default=None, description="Defaults to now.")
    model: str | None = Field(default=None, max_length=128)


class SummaryPatch(SummaryData):
    """PATCH body: an admin's corrections. Only the fields present are changed (null clears
    one), and each is added to admin_edited_fields."""


class GuestDetails(BaseModel):
    """The guest details the admin read on one reply (WIZ-75): only the values it found.

    Dates are real dates; selected_rooms are our room names. A missing (null) value means
    "not read this time" and never clears a stored one.
    """

    model_config = ConfigDict(extra="ignore")

    check_in: date | None = None
    check_out: date | None = None
    nights: Annotated[int, Field(ge=1, le=366)] | None = None
    adults: Annotated[int, Field(ge=0, le=100)] | None = None
    children: Annotated[int, Field(ge=0, le=100)] | None = None
    selected_rooms: TextList = Field(default_factory=list)
