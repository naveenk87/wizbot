"""Storing customer summaries, and deleting old ones (WIZ-38).

Purpose:
    SummaryStore reads and writes one business's customer summaries for the API routes: the
    summariser's PUT (which never overwrites a field an admin corrected), an admin's PATCH
    (which marks the fields it sets as admin-edited) and DELETE (the admin's "Clear summary"
    and data requests). Every query filters on the caller's business_id: another business's
    contact looks the same as one that doesn't exist (ContactNotFound, a 404).

    purge_expired is the daily retention clean-up: it deletes summaries whose contact was
    last seen more than CUSTOMER_SUMMARY_RETENTION_DAYS ago (0 keeps them forever), like the
    webhook log's purge. Summaries are personal data, so nothing here logs their content; the
    clean-up logs a count only.

    record_guest_details (WIZ-75) keeps what the admin's availability check read on a reply
    (real check-in/check-out dates, nights, adults, children, the rooms the guest chose) in
    the summary straight away, so the next reply's Guest details section has it even before
    the background summariser runs. Latest wins: a value read replaces the stored one, a
    value not read keeps it. It never marks a field admin-edited and never changes one.

How it is used:
    app.api.customer_summaries builds a SummaryStore on the request's session. app.main runs
    purge_loop() in the lifespan when the retention is above 0. Tested in
    tests/test_customer_summaries.py (SQLite) and tests/api/test_customer_summaries.py
    (Postgres).

Contents:
    SummaryStore: get, put, patch, delete, record_guest_details (WIZ-75).
    merge_guest_details(data, details, locked): the guest details merged into summary data.
    purge_expired(sessionmaker, retention_days, now): delete summaries past the retention.
    purge_loop(sessionmaker, retention_days, interval_seconds): run it until cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.customer_summary import CustomerSummary
from app.models.messaging import Contact
from app.schemas.customer_summaries import (
    SUMMARY_FIELDS,
    GuestDetails,
    SummaryData,
    SummaryPut,
)
from app.services.customer_stages import ContactNotFound

logger = logging.getLogger(__name__)

# How often the retention clean-up runs: daily.
PURGE_INTERVAL_SECONDS = 24 * 3600

__all__ = [
    "ContactNotFound",
    "SummaryStore",
    "merge_guest_details",
    "purge_expired",
    "purge_loop",
]


def _now() -> datetime:
    return datetime.now(UTC)


def _day(value: date) -> str:
    """A date as the guest details write it, e.g. "Sat 26 Dec 2026" (admin: same format)."""
    return f"{value:%a} {value.day} {value:%b %Y}"


def merge_guest_details(
    data: dict[str, Any], details: GuestDetails, locked: Sequence[str] = ()
) -> dict[str, Any]:
    """`data` (stored summary data) with the guest details merged in (WIZ-75).

    Dates: both read -> check-in, check-out and nights all replaced; check-in only (the
    guest hasn't said how long) -> check-in replaced, and check-out and nights cleared when
    the check-in changed. Adults and children replace the stored counts one by one (party
    notes stay). Selected rooms replace the stored list when any were read. Fields in
    `locked` (admin-edited) are never touched. The admin's
    wizbot_admin.guest_details.apply_guest_details does the same for the prompt.
    """
    out = dict(data)
    if "stay" not in locked and details.check_in is not None:
        stay = dict(out.get("stay") or {})
        check_out = details.check_out
        if check_out is None and details.nights:
            check_out = details.check_in + timedelta(days=details.nights)
        if check_out is not None and check_out > details.check_in:
            stay.update(
                check_in=_day(details.check_in),
                check_out=_day(check_out),
                nights=(check_out - details.check_in).days,
                check_in_date=details.check_in.isoformat(),
                check_out_date=check_out.isoformat(),
            )
        else:
            if stay.get("check_in_date") != details.check_in.isoformat():
                stay.update(check_out=None, nights=None, check_out_date=None)
            stay.update(check_in=_day(details.check_in), check_in_date=details.check_in.isoformat())
        out["stay"] = stay
    if "party" not in locked and (details.adults is not None or details.children is not None):
        party = dict(out.get("party") or {})
        if details.adults is not None:
            party["adults"] = details.adults
        if details.children is not None:
            party["children"] = details.children
        out["party"] = party
    if "selected_rooms" not in locked and details.selected_rooms:
        out["selected_rooms"] = list(details.selected_rooms)
    return out


class SummaryStore:
    """Reads and changes the customer summaries of one business's contacts."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    async def _check_contact(self, contact_id: uuid.UUID) -> None:
        stmt = select(Contact.id).where(
            Contact.business_id == self.business_id, Contact.id == contact_id
        )
        if (await self.session.execute(stmt)).first() is None:
            raise ContactNotFound(str(contact_id))

    async def _row(self, contact_id: uuid.UUID) -> CustomerSummary | None:
        stmt = select(CustomerSummary).where(
            CustomerSummary.business_id == self.business_id,
            CustomerSummary.contact_id == contact_id,
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def get(self, contact_id: uuid.UUID) -> CustomerSummary | None:
        """The contact's summary, or None when there is none yet. Raises ContactNotFound."""
        await self._check_contact(contact_id)
        return await self._row(contact_id)

    def _new_row(self, contact_id: uuid.UUID) -> CustomerSummary:
        row = CustomerSummary(
            contact_id=contact_id,
            business_id=self.business_id,
            data=SummaryData().model_dump(mode="json"),
            admin_edited_fields=[],
        )
        self.session.add(row)
        return row

    async def put(
        self, contact_id: uuid.UUID, body: SummaryPut, *, now: datetime | None = None
    ) -> CustomerSummary:
        """Store a generated summary and commit. Fields an admin edited keep their stored
        value whatever the body says. Raises ContactNotFound."""
        await self._check_contact(contact_id)
        row = await self._row(contact_id) or self._new_row(contact_id)
        data = body.data.model_dump(mode="json")
        edited = list(row.admin_edited_fields or [])
        for name in edited:
            data[name] = (row.data or {}).get(name, data.get(name))
        row.data = data
        row.summarised_through_message_id = body.summarised_through_message_id
        row.summarised_at = body.summarised_at or now or _now()
        row.model = body.model
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def patch(self, contact_id: uuid.UUID, changes: dict[str, Any]) -> CustomerSummary:
        """Apply an admin's corrections (field -> value, None clears) and commit.

        Each field is added to admin_edited_fields so the summariser leaves it alone. Creates
        the summary when there is none yet. Raises ContactNotFound, or ValueError for a field
        that isn't a summary field.
        """
        unknown = set(changes) - set(SUMMARY_FIELDS)
        if unknown:
            raise ValueError(f"unknown summary fields: {sorted(unknown)}")
        await self._check_contact(contact_id)
        row = await self._row(contact_id) or self._new_row(contact_id)
        data = dict(row.data or {})
        data.update(changes)
        # Validate the merged result, so a correction can't break the stored shape.
        row.data = SummaryData.model_validate(data).model_dump(mode="json")
        edited = list(row.admin_edited_fields or [])
        row.admin_edited_fields = edited + [
            f for f in SUMMARY_FIELDS if f in changes and f not in edited
        ]
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def record_guest_details(
        self, contact_id: uuid.UUID, details: GuestDetails
    ) -> CustomerSummary:
        """Merge what the admin read on a reply into the summary and commit (WIZ-75).

        Creates the summary when there is none (summarised_at stays empty, so the next
        refresh is due). Admin-edited fields are left alone and nothing is marked edited.
        Raises ContactNotFound.
        """
        await self._check_contact(contact_id)
        row = await self._row(contact_id) or self._new_row(contact_id)
        merged = merge_guest_details(
            dict(row.data or {}), details, list(row.admin_edited_fields or [])
        )
        row.data = SummaryData.model_validate(merged).model_dump(mode="json")
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(self, contact_id: uuid.UUID) -> bool:
        """Delete the contact's summary and commit; whether there was one. Raises
        ContactNotFound."""
        await self._check_contact(contact_id)
        result = await self.session.execute(
            delete(CustomerSummary).where(
                CustomerSummary.business_id == self.business_id,
                CustomerSummary.contact_id == contact_id,
            )
        )
        await self.session.commit()
        return bool(getattr(result, "rowcount", 0))


async def purge_expired(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
    now: datetime | None = None,
) -> int:
    """Delete summaries of contacts last seen more than `retention_days` ago; how many.

    0 or less keeps every summary. Runs across all businesses: it is internal and takes no
    input.
    """
    if retention_days <= 0:
        return 0
    cutoff = (now or _now()) - timedelta(days=retention_days)
    stale = select(Contact.id).where(Contact.last_seen_at < cutoff)
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(CustomerSummary).where(CustomerSummary.contact_id.in_(stale))
        )
    deleted = int(getattr(result, "rowcount", 0) or 0)
    if deleted:
        logger.info("deleted %d expired customer summar(ies)", deleted)
    return deleted


async def purge_loop(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
    interval_seconds: float = PURGE_INTERVAL_SECONDS,
) -> None:
    """Run purge_expired now and then every `interval_seconds`, until cancelled."""
    while True:
        try:
            await purge_expired(sessionmaker, retention_days=retention_days)
        except Exception:
            logger.exception("failed to delete expired customer summaries")
        await asyncio.sleep(interval_seconds)
