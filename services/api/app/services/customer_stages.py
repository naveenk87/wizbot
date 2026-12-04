"""Reading and changing customer stages, and moving them on by date (WIZ-39).

Purpose:
    StageStore is the only code that writes a stage for a request: the admin's PUT (and later
    a booking integration). advance_due is the hourly job that moves booked -> staying on the
    check-in date and booked/staying -> past the day after check-out, in
    CUSTOMER_STAGE_TIMEZONE. Nothing in the answer path (WIZ-12, the admin's answer_question)
    writes a stage, so a customer saying "I've paid" changes nothing.

    Every StageStore query filters on the caller's business_id: another business's contact
    looks the same as one that doesn't exist (ContactNotFound, a 404). Stage values and dates
    are personal data, so nothing here logs them; the job logs counts only.

How it is used:
    app.api.customer_stages builds a StageStore on the request's session. app.main starts
    advance_loop() in the lifespan when CUSTOMER_STAGES_ENABLED and
    CUSTOMER_STAGE_AUTO_ADVANCE are true. Tested in tests/test_customer_stages.py (SQLite)
    and tests/api/test_customer_stages.py (Postgres).

Contents:
    StageView: a contact's stage as the API returns it (enquirer when there is no row).
    ContactNotFound: no such contact for this business.
    StageStore: get, set, events.
    next_stage(stage, check_in, check_out, today): where the dates say a stage should be.
    today_in(timezone, now): the local date in a timezone.
    advance_due(sessionmaker, timezone, now): apply next_stage to every dated stage.
    advance_loop(sessionmaker, timezone, interval_seconds): run advance_due until cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.customer_stage import (
    DEFAULT_STAGE,
    STAGE_LABELS,
    CustomerStage,
    CustomerStageEvent,
    CustomerStageKey,
    StageSource,
)
from app.models.messaging import Contact

logger = logging.getLogger(__name__)

MAX_EVENTS = 200
# Stages the date job moves on; enquirer and past never change by date.
DATED_STAGES = (CustomerStageKey.BOOKED, CustomerStageKey.STAYING)


class ContactNotFound(LookupError):
    """The business has no contact with this id."""


@dataclass(frozen=True)
class StageView:
    """A contact's current stage. With no stored row: enquirer, no dates, never changed."""

    stage: CustomerStageKey = DEFAULT_STAGE
    check_in: date | None = None
    check_out: date | None = None
    changed_at: datetime | None = None
    changed_by: str | None = None
    source: StageSource | None = None

    @property
    def label(self) -> str:
        """The stage's display label."""
        return STAGE_LABELS[self.stage]

    @classmethod
    def from_row(cls, row: CustomerStage | None) -> StageView:
        """The view of a stored row, or the default when there is none."""
        if row is None:
            return cls()
        return cls(
            stage=CustomerStageKey(row.stage),
            check_in=row.check_in,
            check_out=row.check_out,
            changed_at=row.changed_at,
            changed_by=row.changed_by,
            source=StageSource(row.source),
        )


def _now() -> datetime:
    return datetime.now(UTC)


class StageStore:
    """Reads and changes the stages of one business's contacts."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    async def _check_contact(self, contact_id: uuid.UUID) -> None:
        stmt = select(Contact.id).where(
            Contact.business_id == self.business_id, Contact.id == contact_id
        )
        if (await self.session.execute(stmt)).first() is None:
            raise ContactNotFound(str(contact_id))

    async def _row(self, contact_id: uuid.UUID) -> CustomerStage | None:
        stmt = select(CustomerStage).where(
            CustomerStage.business_id == self.business_id, CustomerStage.contact_id == contact_id
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def get(self, contact_id: uuid.UUID) -> StageView:
        """The contact's stage (enquirer when none is stored). Raises ContactNotFound."""
        await self._check_contact(contact_id)
        return StageView.from_row(await self._row(contact_id))

    async def set(
        self,
        contact_id: uuid.UUID,
        stage: CustomerStageKey,
        *,
        check_in: date | None = None,
        check_out: date | None = None,
        source: StageSource = StageSource.ADMIN,
        changed_by: str | None = None,
        now: datetime | None = None,
    ) -> tuple[StageView, bool]:
        """Set the stage and confirmed dates (None clears a date) and commit.

        Returns the new view and whether anything was written. The same stage and dates
        again writes nothing. A change of stage appends one CustomerStageEvent; a change of
        dates alone updates the row without an event. Raises ContactNotFound, or ValueError
        when check_out is before check_in.
        """
        if check_in and check_out and check_out < check_in:
            raise ValueError("check_out must be on or after check_in")
        await self._check_contact(contact_id)
        row = await self._row(contact_id)
        current = StageView.from_row(row)
        if (current.stage, current.check_in, current.check_out) == (stage, check_in, check_out):
            return current, False
        now = now or _now()
        if row is None:
            row = CustomerStage(contact_id=contact_id, business_id=self.business_id)
            self.session.add(row)
        row.stage = stage
        row.check_in = check_in
        row.check_out = check_out
        row.changed_at = now
        row.changed_by = changed_by
        row.source = source
        if current.stage != stage:
            self.session.add(
                CustomerStageEvent(
                    business_id=self.business_id,
                    contact_id=contact_id,
                    from_stage=current.stage,
                    to_stage=stage,
                    source=source,
                    changed_by=changed_by,
                    at=now,
                )
            )
        await self.session.commit()
        return StageView.from_row(row), True

    async def events(
        self, contact_id: uuid.UUID, limit: int = MAX_EVENTS
    ) -> list[CustomerStageEvent]:
        """The contact's stage changes, newest first. Raises ContactNotFound."""
        await self._check_contact(contact_id)
        stmt = (
            select(CustomerStageEvent)
            .where(
                CustomerStageEvent.business_id == self.business_id,
                CustomerStageEvent.contact_id == contact_id,
            )
            .order_by(CustomerStageEvent.at.desc(), CustomerStageEvent.id.desc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars())


def next_stage(
    stage: CustomerStageKey, check_in: date | None, check_out: date | None, today: date
) -> CustomerStageKey | None:
    """The stage the confirmed dates say the customer is in today, or None for no change.

    booked or staying -> past from the day after check-out (so a booked stay whose dates have
    both passed goes straight to past); booked -> staying from the check-in date. Without
    dates, or for enquirer and past, nothing changes.
    """
    if stage not in DATED_STAGES:
        return None
    if check_out is not None and today > check_out:
        return CustomerStageKey.PAST
    if stage == CustomerStageKey.BOOKED and check_in is not None and today >= check_in:
        return CustomerStageKey.STAYING
    return None


def today_in(timezone: str, now: datetime | None = None) -> date:
    """The date in `timezone` (an IANA name such as Europe/London) at `now` (default: now)."""
    now = now or _now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(ZoneInfo(timezone)).date()


async def advance_due(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    timezone: str,
    now: datetime | None = None,
) -> int:
    """Move every dated booked/staying stage on to where its dates say it is; commit.

    Each move is recorded as an event with source "schedule" and no changed_by. Returns how
    many stages moved. Runs across all businesses: it is internal and never takes input.
    """
    now = now or _now()
    today = today_in(timezone, now)
    moved = 0
    async with sessionmaker() as session:
        stmt = (
            select(CustomerStage)
            .where(
                CustomerStage.stage.in_(DATED_STAGES),
                or_(CustomerStage.check_in.is_not(None), CustomerStage.check_out.is_not(None)),
            )
            .with_for_update(skip_locked=True)
        )
        for row in (await session.execute(stmt)).scalars():
            current = CustomerStageKey(row.stage)
            target = next_stage(current, row.check_in, row.check_out, today)
            if target is None:
                continue
            row.stage = target
            row.changed_at = now
            row.changed_by = None
            row.source = StageSource.SCHEDULE
            session.add(
                CustomerStageEvent(
                    business_id=row.business_id,
                    contact_id=row.contact_id,
                    from_stage=current,
                    to_stage=target,
                    source=StageSource.SCHEDULE,
                    changed_by=None,
                    at=now,
                )
            )
            moved += 1
        await session.commit()
    if moved:
        logger.info("moved %d customer stage(s) on by date", moved)
    return moved


async def advance_loop(
    sessionmaker: async_sessionmaker[AsyncSession], *, timezone: str, interval_seconds: float
) -> None:
    """Run advance_due now and then every `interval_seconds`, until cancelled."""
    while True:
        try:
            await advance_due(sessionmaker, timezone=timezone)
        except Exception:
            logger.exception("failed to move customer stages on by date")
        await asyncio.sleep(interval_seconds)
