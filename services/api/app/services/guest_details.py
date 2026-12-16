"""Storing the guest's details against the chat (WIZ-75).

Purpose:
    GuestDetailsStore reads and writes one business's guest details (app.models.guest_details):
    `record` merges what an auto-reply read from the guest's messages (latest value wins, a
    value not read keeps the stored one, admin-corrected fields are never touched), `patch`
    applies an admin's corrections from the Chats panel (marking them admin-edited), `delete`
    clears them. Every query filters on the caller's business_id: another business's contact
    looks the same as one that doesn't exist (ContactNotFound, a 404).

    merge_read() is the merge, on plain field values, so it can be tested on its own; the
    admin's wizbot_admin.guest_details.merge_read does the same for the prompt it builds before
    services/api stores the result. Nothing here logs the values (personal data).

How it is used:
    app.api.guest_details builds a GuestDetailsStore on the request's session;
    app.services.auto_reply sends the stored details with each /internal/replies body and
    records what the reply read before sending. The retention clean-up is
    app.services.customer_summaries.purge_expired.

Contents:
    merge_read(values, read, locked): the stored values with a reply's read merged in.
    GuestDetailsStore: get, record, patch, delete.
    as_json(row): the stored details as GuestDetailsData JSON (the /internal/replies body).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guest_details import GuestDetails
from app.models.messaging import Contact
from app.schemas.guest_details import GUEST_FIELDS, GuestDetailsData, GuestDetailsRead
from app.services.customer_stages import ContactNotFound

__all__ = ["ContactNotFound", "GuestDetailsStore", "as_json", "merge_read"]

LIST_FIELDS = ("selected_rooms", "special_requests")


def merge_read(
    values: dict[str, Any], read: GuestDetailsRead, locked: Sequence[str] = ()
) -> dict[str, Any]:
    """`values` (field -> stored value) with what a reply read merged in.

    Name, counts and lists: a value read replaces the stored one (a list read, even empty, is
    the guest's whole current list). Dates: check-in with check-out or nights replaces the
    whole stay; check-in alone replaces it, and clears check-out and nights when it moved;
    nights alone moves check-out from the stored check-in. Adults known -> party_size is
    adults + children; a new total that the stored split doesn't add up to clears the split.
    Fields in `locked` (admin-edited) are never changed.
    """
    out = dict(values)

    def put(name: str, value: Any) -> None:
        if name not in locked:
            out[name] = value

    if read.name is not None:
        put("name", read.name)
    for name in LIST_FIELDS:
        value = getattr(read, name)
        if value is not None:
            put(name, list(value))
    check_in = read.check_in
    check_out = read.check_out
    if check_in is None and read.nights and out.get("check_in"):
        check_in = out["check_in"]  # "make it 3 nights": the stored check-in stays
    if check_in is not None:
        if check_out is None and read.nights:
            check_out = check_in + timedelta(days=read.nights)
        if check_out is not None and check_out > check_in:
            put("check_in", check_in)
            put("check_out", check_out)
            put("nights", (check_out - check_in).days)
        elif check_in != out.get("check_in"):
            put("check_in", check_in)
            put("check_out", None)
            put("nights", None)
    for name in ("adults", "children", "party_size"):
        value = getattr(read, name)
        if value is not None:
            put(name, value)
    known = (out.get("adults") or 0) + (out.get("children") or 0)
    if read.party_size is not None and read.adults is None and known != read.party_size:
        put("adults", None)  # "now we are 4": the old split no longer adds up
        put("children", None)
    if out.get("adults") is not None and (read.adults is not None or read.children is not None):
        put("party_size", (out["adults"] + (out.get("children") or 0)) or None)
    return out


def _values(row: GuestDetails) -> dict[str, Any]:
    return {name: getattr(row, name) for name in GUEST_FIELDS}


def as_json(row: GuestDetails | None) -> dict[str, Any] | None:
    """The stored details as GuestDetailsData JSON, with admin_edited_fields; None for none."""
    if row is None:
        return None
    data = GuestDetailsData.model_validate(_values(row)).model_dump(mode="json")
    return {"data": data, "admin_edited_fields": list(row.admin_edited_fields or [])}


class GuestDetailsStore:
    """Reads and changes the guest details of one business's contacts."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    async def _check_contact(self, contact_id: uuid.UUID) -> None:
        stmt = select(Contact.id).where(
            Contact.business_id == self.business_id, Contact.id == contact_id
        )
        if (await self.session.execute(stmt)).first() is None:
            raise ContactNotFound(str(contact_id))

    async def _row(self, contact_id: uuid.UUID) -> GuestDetails | None:
        stmt = select(GuestDetails).where(
            GuestDetails.business_id == self.business_id,
            GuestDetails.contact_id == contact_id,
        )
        return (await self.session.execute(stmt)).scalars().first()

    def _new_row(self, contact_id: uuid.UUID) -> GuestDetails:
        row = GuestDetails(
            contact_id=contact_id,
            business_id=self.business_id,
            selected_rooms=[],
            special_requests=[],
            admin_edited_fields=[],
        )
        self.session.add(row)
        return row

    def _apply(self, row: GuestDetails, values: dict[str, Any]) -> None:
        # Validate the merged result, so nothing can break the stored shape.
        checked = GuestDetailsData.model_validate(values)
        for name in GUEST_FIELDS:
            setattr(row, name, getattr(checked, name))

    async def get(self, contact_id: uuid.UUID) -> GuestDetails | None:
        """The contact's details, or None when there are none yet. Raises ContactNotFound."""
        await self._check_contact(contact_id)
        return await self._row(contact_id)

    async def record(
        self,
        contact_id: uuid.UUID,
        read: GuestDetailsRead,
        *,
        through_message_id: uuid.UUID | None = None,
    ) -> GuestDetails:
        """Merge what a reply read (merge_read) and commit; creates the row when there is
        none. Admin-edited fields are left alone and nothing is marked edited. Raises
        ContactNotFound."""
        await self._check_contact(contact_id)
        row = await self._row(contact_id) or self._new_row(contact_id)
        locked = list(row.admin_edited_fields or [])
        self._apply(row, merge_read(_values(row), read, locked))
        if through_message_id is not None:
            row.updated_through_message_id = through_message_id
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def patch(self, contact_id: uuid.UUID, changes: dict[str, Any]) -> GuestDetails:
        """Apply an admin's corrections (field -> value, None clears) and commit.

        Each field is added to admin_edited_fields so replies leave it alone. Creates the row
        when there is none yet. Raises ContactNotFound, or ValueError for an unknown field.
        """
        unknown = set(changes) - set(GUEST_FIELDS)
        if unknown:
            raise ValueError(f"unknown guest detail fields: {sorted(unknown)}")
        await self._check_contact(contact_id)
        row = await self._row(contact_id) or self._new_row(contact_id)
        values = _values(row)
        values.update(changes)
        for name in LIST_FIELDS:
            values[name] = values.get(name) or []
        self._apply(row, values)
        edited = list(row.admin_edited_fields or [])
        row.admin_edited_fields = edited + [
            f for f in GUEST_FIELDS if f in changes and f not in edited
        ]
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(self, contact_id: uuid.UUID) -> bool:
        """Delete the contact's details and commit; whether there were any. Raises
        ContactNotFound."""
        await self._check_contact(contact_id)
        result = await self.session.execute(
            delete(GuestDetails).where(
                GuestDetails.business_id == self.business_id,
                GuestDetails.contact_id == contact_id,
            )
        )
        await self.session.commit()
        return bool(getattr(result, "rowcount", 0))
