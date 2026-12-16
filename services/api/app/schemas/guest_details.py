"""Request and response bodies of the guest details API (WIZ-75).

Purpose:
    The JSON shapes for GET, PATCH and DELETE /v1/contacts/{contact_id}/guest-details, and
    for the details an auto-reply read (GuestDetailsRead, in the admin's /internal/replies
    response). GuestDetailsData is the stored record: every field optional, dates as real
    dates, strings up to 200 characters and lists up to 10 items. The admin's
    wizbot_admin.guest_details has the same fields and merge rules.

How it is used:
    app.api.guest_details validates bodies with these; app.services.guest_details and
    app.services.auto_reply use GuestDetailsRead.

Contents:
    MAX_TEXT, MAX_ITEMS, GUEST_FIELDS: the caps and the field names.
    GuestDetailsData: the details. GuestDetailsOut: stored details with their meta.
    GuestDetailsPatch: an admin's corrections. GuestDetailsRead: what one reply read.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

MAX_TEXT = 200
MAX_ITEMS = 10
GUEST_FIELDS = (
    "name",
    "check_in",
    "check_out",
    "nights",
    "adults",
    "children",
    "party_size",
    "selected_rooms",
    "special_requests",
)

Text = Annotated[str, Field(max_length=MAX_TEXT)]
TextList = Annotated[list[Text], Field(max_length=MAX_ITEMS)]
Nights = Annotated[int, Field(ge=1, le=366)]
Count = Annotated[int, Field(ge=0, le=100)]
People = Annotated[int, Field(ge=1, le=100)]


class GuestDetailsData(BaseModel):
    """The guest's details for their stay. Every field is optional."""

    model_config = ConfigDict(extra="forbid")

    name: Text | None = Field(default=None, description="The name the guest gave.")
    check_in: date | None = None
    check_out: date | None = None
    nights: Nights | None = None
    adults: Count | None = None
    children: Count | None = None
    party_size: People | None = Field(
        default=None, description="Total people (adults + children, or the total they gave)."
    )
    selected_rooms: TextList = Field(
        default_factory=list, description="The rooms the guest chose, by our room names."
    )
    special_requests: TextList = Field(default_factory=list)


class GuestDetailsOut(BaseModel):
    """Stored guest details and their meta."""

    data: GuestDetailsData
    admin_edited_fields: list[str] = Field(
        description="Fields an admin corrected; replies never overwrite them."
    )
    updated_through_message_id: uuid.UUID | None = Field(
        description="The newest guest message a reply read them from."
    )
    created_at: datetime
    updated_at: datetime


class GuestDetailsPatch(GuestDetailsData):
    """PATCH body: an admin's corrections. Only the fields present are changed (null clears
    one), and each is added to admin_edited_fields."""


class GuestDetailsRead(BaseModel):
    """What one auto-reply read from the guest's messages (the admin's response).

    None means "not read this time" and keeps the stored value; a list (even []) is the
    guest's whole current list and replaces the stored one.
    """

    model_config = ConfigDict(extra="ignore")

    name: Text | None = None
    check_in: date | None = None
    check_out: date | None = None
    nights: Nights | None = None
    adults: Count | None = None
    children: Count | None = None
    party_size: People | None = None
    selected_rooms: TextList | None = None
    special_requests: TextList | None = None
