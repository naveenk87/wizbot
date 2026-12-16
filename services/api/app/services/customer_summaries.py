"""Storing customer summaries, and deleting old ones (WIZ-38).

Purpose:
    SummaryStore reads and writes one business's customer summaries for the API routes: the
    summariser's PUT (which never overwrites a field an admin corrected), an admin's PATCH
    (which marks the fields it sets as admin-edited) and DELETE (the admin's "Clear summary"
    and data requests). Every query filters on the caller's business_id: another business's
    contact looks the same as one that doesn't exist (ContactNotFound, a 404).

    purge_expired is the daily retention clean-up: it deletes summaries whose contact was
    last seen more than CUSTOMER_SUMMARY_RETENTION_DAYS ago (0 keeps them forever), like the
    webhook log's purge; it deletes the contact's guest details (WIZ-75) too. Summaries are
    personal data, so nothing here logs their content; the clean-up logs a count only.

How it is used:
    app.api.customer_summaries builds a SummaryStore on the request's session. app.main runs
    purge_loop() in the lifespan when the retention is above 0. Tested in
    tests/test_customer_summaries.py (SQLite) and tests/api/test_customer_summaries.py
    (Postgres).

Contents:
    SummaryStore: get, put, patch, delete.
    purge_expired(sessionmaker, retention_days, now): delete summaries past the retention.
    purge_loop(sessionmaker, retention_days, interval_seconds): run it until cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.customer_summary import CustomerSummary
from app.models.guest_details import GuestDetails
from app.models.messaging import Contact
from app.schemas.customer_summaries import SUMMARY_FIELDS, SummaryData, SummaryPut
from app.services.customer_stages import ContactNotFound

logger = logging.getLogger(__name__)

# How often the retention clean-up runs: daily.
PURGE_INTERVAL_SECONDS = 24 * 3600

__all__ = ["ContactNotFound", "SummaryStore", "purge_expired", "purge_loop"]


def _now() -> datetime:
    return datetime.now(UTC)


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

    The contacts' guest details (WIZ-75) go at the same time (not counted). 0 or less keeps
    every summary. Runs across all businesses: it is internal and takes no input.
    """
    if retention_days <= 0:
        return 0
    cutoff = (now or _now()) - timedelta(days=retention_days)
    stale = select(Contact.id).where(Contact.last_seen_at < cutoff)
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(CustomerSummary).where(CustomerSummary.contact_id.in_(stale))
        )
        await session.execute(delete(GuestDetails).where(GuestDetails.contact_id.in_(stale)))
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
