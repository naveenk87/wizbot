"""Room availability from iCal feeds: config, fetching, parsing and the cache (WIZ-47).

Purpose:
    Grand Beach Villa's channel manager (MeruSync) has no API, but it publishes iCal feeds of
    the nights a room (or the whole property) is not available. This module turns those feeds
    into a cached list of blocked nights per feed, so an auto-reply can tell a guest which
    rooms are free for their dates without waiting on MeruSync.

    What the feeds mean (checked against MeruSync's Rates & Inventory > Calendar View on
    2026-12-08): the property feed (`Property ICal`) lists exactly the grey "not available"
    dates of the Calendar View's Hotel tab, so a night in it closes the whole property, not
    "every room is booked". Rooms can be taken on nights the property feed leaves open, so
    per-room feeds are needed to say which rooms are free. Hence two scopes: a "property" feed
    closes every unit on its nights, a "unit" feed closes one unit.

    - Config: AVAILABILITY_SOURCES (a secret, see app.config) gives each business its feeds:
      key, unit name, scope, iCal URL, Book Now URL and optionally the room code WIZ-48's
      bookings use (R1..R7). parse_sources() validates it; errors never quote a URL.
    - Fetching: ICalAvailabilityProvider (the AvailabilityProvider interface) fetches a feed
      with a timeout and retries with backoff, and parses it with the icalendar library. Only
      the dates of each VEVENT are read (all-day dates; a timed event counts by its date), so
      guest names in SUMMARY or DESCRIPTION (MeruSync's "Need Guest" option) are never read
      or stored. Cancelled and transparent events don't block. A night is blocked from DTSTART
      up to, not including, DTEND.
    - Cache: AvailabilityService.refresh() fetches every feed whose last try is older than
      AVAILABILITY_POLL_SECONDS and stores its blocked nights in availability_feeds with
      fetched_at. A failed fetch records the error (no URL) and keeps the last good copy.
      availability_loop() runs refresh() in the lifespan; reads never fetch.
    - Snapshot: snapshot() gives a business's feeds as JSON for the admin: blocked nights as
      date ranges, fetched_at, data age and whether it is stale (older than
      AVAILABILITY_STALE_MINUTES, or never fetched). The admin decides which units are free.
    - Checks: record_check() keeps each contact's last check for the Chats page.

    Feed URLs are never logged, stored in the database or returned by any route: FeedSource
    hides its URL from repr, FeedError messages are fixed strings, and httpx's request log is
    turned down in app.logging.

How it is used:
    app.main builds AvailabilityService when AVAILABILITY_ENABLED and runs availability_loop.
    The reply worker (app.services.auto_reply) puts snapshot() into the POST /internal/replies
    body and stores the admin's result with record_check(). app.api.availability serves
    GET /v1/availability and GET /v1/contacts/{id}/availability-check.

Contents:
    SCOPES, FeedSource, parse_sources(raw): the AVAILABILITY_SOURCES config.
    AvailabilityConfig: the AVAILABILITY_* settings.
    parse_ical(data, today, horizon_days): blocked nights and the event count of one feed.
    night_ranges(nights): sorted nights as [start, end) ranges.
    FeedError, FeedResult, AvailabilityProvider, ICalAvailabilityProvider: fetching.
    AvailabilityService: refresh(), snapshot(), record_check(), last_check().
    availability_loop(service, interval_seconds): refresh until cancelled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.availability import CHECK_STATUSES, AvailabilityCheck, AvailabilityFeed
from app.schemas.conversations import utc

logger = logging.getLogger(__name__)

SCOPES = ("property", "unit")
_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# A feed bigger than this is refused (MeruSync's year of nights is about 55 KB).
MAX_FEED_BYTES = 2 * 1024 * 1024
RETRY_STATUSES = {429, 500, 502, 503, 504}


def _now() -> datetime:
    return datetime.now(UTC)


# ----- Config -----


@dataclass(frozen=True)
class FeedSource:
    """One iCal feed of one business. The URL is a secret: it is left out of repr."""

    business_id: str
    key: str
    unit: str
    ical_url: str = field(repr=False)
    book_url: str | None = None
    scope: str = "unit"
    room_code: str | None = None


def _https_url(value: Any, where: str, name: str, *, required: bool) -> str | None:
    if value in (None, "") and not required:
        return None
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        raise ValueError(f"{where}: {name} must be an http(s) URL")
    return value


def parse_sources(raw: str) -> dict[str, list[FeedSource]]:
    """AVAILABILITY_SOURCES as {business_id: [FeedSource, ...]}; "" gives {}.

    Raises ValueError naming the business and feed that is wrong, never a URL.
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"AVAILABILITY_SOURCES is not valid JSON (line {exc.lineno})") from None
    if not isinstance(data, dict):
        raise ValueError("AVAILABILITY_SOURCES must be a JSON object of business id -> feeds")
    out: dict[str, list[FeedSource]] = {}
    for business_id, feeds in data.items():
        if not isinstance(feeds, list):
            raise ValueError(f"AVAILABILITY_SOURCES[{business_id!r}] must be a list of feeds")
        seen: set[str] = set()
        parsed: list[FeedSource] = []
        for n, feed in enumerate(feeds):
            where = f"AVAILABILITY_SOURCES[{business_id!r}][{n}]"
            if not isinstance(feed, dict):
                raise ValueError(f"{where} must be an object")
            key = feed.get("key")
            if not isinstance(key, str) or not _KEY.match(key):
                raise ValueError(f"{where}: key must be lower-case letters, digits, - or _")
            if key in seen:
                raise ValueError(f"{where}: key {key!r} is used twice")
            seen.add(key)
            unit = feed.get("unit")
            if not isinstance(unit, str) or not unit.strip() or len(unit) > 80:
                raise ValueError(f"{where}: unit must be a name of 1 to 80 characters")
            scope = feed.get("scope", "unit")
            if scope not in SCOPES:
                raise ValueError(f"{where}: scope must be one of {', '.join(SCOPES)}")
            room_code = feed.get("room_code")
            if room_code is not None and not isinstance(room_code, str):
                raise ValueError(f"{where}: room_code must be a string")
            parsed.append(
                FeedSource(
                    business_id=business_id,
                    key=key,
                    unit=unit.strip(),
                    ical_url=_https_url(feed.get("ical_url"), where, "ical_url", required=True)
                    or "",
                    book_url=_https_url(feed.get("book_url"), where, "book_url", required=False),
                    scope=scope,
                    room_code=room_code,
                )
            )
        out[business_id] = parsed
    return out


@dataclass(frozen=True)
class AvailabilityConfig:
    """The AVAILABILITY_* settings, with the sources parsed."""

    enabled: bool = False
    sources: dict[str, list[FeedSource]] = field(default_factory=dict)
    poll_seconds: int = 300
    fetch_timeout_seconds: float = 10.0
    fetch_attempts: int = 3
    stale_minutes: int = 30
    horizon_days: int = 400

    @classmethod
    def from_settings(cls, settings: Settings) -> AvailabilityConfig:
        """The config from the API's Settings. Bad AVAILABILITY_SOURCES fails at start-up
        when the feature is on (and is ignored when it is off)."""
        sources = (
            parse_sources(settings.availability_sources.get_secret_value())
            if settings.availability_enabled
            else {}
        )
        return cls(
            enabled=settings.availability_enabled,
            sources=sources,
            poll_seconds=max(30, settings.availability_poll_seconds),
            fetch_timeout_seconds=max(1.0, settings.availability_fetch_timeout_seconds),
            fetch_attempts=max(1, settings.availability_fetch_attempts),
            stale_minutes=max(1, settings.availability_stale_minutes),
            horizon_days=max(1, settings.availability_horizon_days),
        )

    def feeds(self, business_id: str) -> list[FeedSource]:
        """The business's feeds (none when the feature is off)."""
        return self.sources.get(business_id, []) if self.enabled else []


# ----- Parsing -----


class FeedError(Exception):
    """A feed couldn't be fetched or read. The message is fixed text, never a URL."""


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def parse_ical(data: bytes, *, today: date, horizon_days: int = 400) -> tuple[set[date], int]:
    """The nights `data` (an iCal calendar) marks not available, and its VEVENT count.

    Only DTSTART, DTEND/DURATION, STATUS and TRANSP are read; SUMMARY, DESCRIPTION and every
    other property (guest names, with MeruSync's "Need Guest") are ignored. Nights before
    yesterday or more than `horizon_days` ahead are dropped. Raises FeedError when `data` is
    not a calendar.
    """
    from icalendar import Calendar

    try:
        calendar = Calendar.from_ical(data)
    except Exception as exc:  # noqa: BLE001 - icalendar raises several types
        raise FeedError("not a valid iCal calendar") from exc
    if getattr(calendar, "name", "") != "VCALENDAR":
        raise FeedError("not a valid iCal calendar")
    first, last = today - timedelta(days=1), today + timedelta(days=horizon_days)
    nights: set[date] = set()
    count = 0
    for event in calendar.walk("VEVENT"):
        count += 1
        if str(event.get("STATUS", "")).upper() == "CANCELLED":
            continue
        if str(event.get("TRANSP", "")).upper() == "TRANSPARENT":
            continue
        start_prop = event.get("DTSTART")
        start = _as_date(start_prop.dt) if start_prop is not None else None
        if start is None:
            continue
        end_prop = event.get("DTEND")
        end = _as_date(end_prop.dt) if end_prop is not None else None
        if end is None and event.get("DURATION") is not None:
            end = start + timedelta(days=max(1, event.get("DURATION").dt.days))
        if end is None or end <= start:
            end = start + timedelta(days=1)  # an all-day event with no end is one night
        night = max(start, first)
        while night < end and night <= last:
            nights.add(night)
            night += timedelta(days=1)
    return nights, count


def night_ranges(nights: Iterable[date]) -> list[list[str]]:
    """Nights as sorted [start, end) ISO date ranges (end is the morning after the last)."""
    out: list[list[str]] = []
    start: date | None = None
    prev: date | None = None
    for night in sorted(set(nights)):
        if prev is not None and night == prev + timedelta(days=1):
            prev = night
            continue
        if start is not None and prev is not None:
            out.append([start.isoformat(), (prev + timedelta(days=1)).isoformat()])
        start = prev = night
    if start is not None and prev is not None:
        out.append([start.isoformat(), (prev + timedelta(days=1)).isoformat()])
    return out


# ----- Fetching -----


@dataclass(frozen=True)
class FeedResult:
    """One feed as fetched: its blocked nights and how many events it had."""

    nights: frozenset[date]
    event_count: int


class AvailabilityProvider(Protocol):
    """Where blocked nights come from. ICalAvailabilityProvider reads iCal feeds; WIZ-48's
    own bookings (app.services.bookings.booked_nights) could become a second provider."""

    async def fetch(self, source: FeedSource) -> FeedResult:
        """The feed's blocked nights now. Raises FeedError."""
        ...


class ICalAvailabilityProvider:
    """Fetches and parses iCal feeds over HTTP, with a timeout and retries with backoff."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        timeout: float = 10.0,
        attempts: int = 3,
        backoff_seconds: float = 1.0,
        horizon_days: int = 400,
        today: Callable[[], date] = lambda: _now().date(),
    ) -> None:
        self.http = http
        self.timeout = timeout
        self.attempts = max(1, attempts)
        self.backoff_seconds = backoff_seconds
        self.horizon_days = horizon_days
        self.today = today

    async def _get(self, source: FeedSource) -> bytes:
        try:
            resp = await self.http.get(
                source.ical_url,
                timeout=self.timeout,
                follow_redirects=True,
                headers={"Accept": "text/calendar, */*;q=0.5"},
            )
        except httpx.TimeoutException:
            raise FeedError("timed out") from None
        except httpx.HTTPError as exc:  # the exception text holds the URL: never use it
            raise FeedError(f"request failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise FeedError(f"HTTP {resp.status_code}")
        if len(resp.content) > MAX_FEED_BYTES:
            raise FeedError("feed too large")
        return resp.content

    async def fetch(self, source: FeedSource) -> FeedResult:
        """The feed's blocked nights. Timeouts, connection errors, 429 and 5xx are retried
        up to `attempts` times, waiting backoff_seconds, then twice that, and so on."""
        for attempt in range(1, self.attempts + 1):
            try:
                body = await self._get(source)
                nights, count = parse_ical(body, today=self.today(), horizon_days=self.horizon_days)
                return FeedResult(frozenset(nights), count)
            except FeedError as exc:
                text = str(exc)
                retry = text == "timed out" or text.startswith("request failed")
                retry |= text.startswith("HTTP ") and int(text[5:]) in RETRY_STATUSES
                if not retry or attempt >= self.attempts:
                    raise
                await asyncio.sleep(self.backoff_seconds * 2 ** (attempt - 1))
        raise FeedError("no attempts")  # pragma: no cover - the loop always returns or raises


# ----- The cache -----


class AvailabilityService:
    """Keeps every configured feed's blocked nights in availability_feeds (see the module
    docstring)."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        config: AvailabilityConfig,
        provider: AvailabilityProvider,
        *,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.config = config
        self.provider = provider
        self.clock = clock

    async def refresh(self, business_id: str | None = None, *, force: bool = False) -> int:
        """Fetch the feeds (of one business, or all) whose last try is older than the poll
        interval (all of them with force). Returns how many were fetched successfully."""
        if not self.config.enabled:
            return 0
        businesses = [business_id] if business_id else list(self.config.sources)
        ok = 0
        for business in businesses:
            for source in self.config.feeds(business):
                if not force and not await self._due(source):
                    continue
                ok += await self._refresh_one(source)
        return ok

    async def _due(self, source: FeedSource) -> bool:
        async with self.sessionmaker() as session:
            last = await session.scalar(
                select(AvailabilityFeed.last_attempt_at).where(
                    AvailabilityFeed.business_id == source.business_id,
                    AvailabilityFeed.feed_key == source.key,
                )
            )
        if last is None:
            return True
        return self.clock() - utc(last) >= timedelta(seconds=self.config.poll_seconds)

    async def _refresh_one(self, source: FeedSource) -> int:
        started = self.clock()
        result: FeedResult | None = None
        error = ""
        try:
            result = await self.provider.fetch(source)
        except FeedError as exc:
            error = str(exc)[:200]
        except Exception as exc:  # noqa: BLE001 - one broken feed never stops the others
            error = f"unexpected error ({type(exc).__name__})"
        async with self.sessionmaker() as session:
            row = await session.get(AvailabilityFeed, (source.business_id, source.key))
            if row is None:
                row = AvailabilityFeed(
                    business_id=source.business_id,
                    feed_key=source.key,
                    blocked_nights=[],
                    event_count=0,
                    last_status="never",
                    consecutive_failures=0,
                )
                session.add(row)
            row.last_attempt_at = started
            if result is not None:
                row.blocked_nights = sorted(n.isoformat() for n in result.nights)
                row.event_count = result.event_count
                row.fetched_at = started
                row.last_status = "ok"
                row.last_error = None
                row.consecutive_failures = 0
            else:
                row.last_status = "error"
                row.last_error = error
                row.consecutive_failures = (row.consecutive_failures or 0) + 1
            try:
                await session.commit()
            except IntegrityError:  # another API task inserted the row first; it has fresh data
                await session.rollback()
        extra = {"business_id": source.business_id, "feed_key": source.key}
        if result is None:
            logger.warning("availability feed fetch failed", extra={**extra, "error": error})
            return 0
        logger.info(
            "availability feed fetched",
            extra={**extra, "events": result.event_count, "blocked_nights": len(result.nights)},
        )
        return 1

    async def snapshot(self, session: AsyncSession, business_id: str) -> dict[str, Any]:
        """The business's feeds as JSON for the admin (see app.schemas.availability).

        status: not_configured (feature off or no feeds), ok, stale (some feed is older than
        AVAILABILITY_STALE_MINUTES) or unavailable (some feed has never been fetched).
        """
        now = self.clock()
        sources = self.config.feeds(business_id)
        base: dict[str, Any] = {
            "enabled": self.config.enabled,
            "status": "not_configured",
            "generated_at": now.isoformat(),
            "stale_after_minutes": self.config.stale_minutes,
            "fetched_at": None,
            "age_seconds": None,
            "feeds": [],
        }
        if not sources:
            return base
        rows = {
            r.feed_key: r
            for r in (
                await session.execute(
                    select(AvailabilityFeed).where(AvailabilityFeed.business_id == business_id)
                )
            ).scalars()
        }
        stale_after = timedelta(minutes=self.config.stale_minutes)
        feeds = []
        oldest: datetime | None = None
        never = stale = False
        for source in sources:
            row = rows.get(source.key)
            fetched = utc(row.fetched_at) if row is not None and row.fetched_at else None
            age = int((now - fetched).total_seconds()) if fetched else None
            feed_stale = fetched is None or now - fetched > stale_after
            never |= fetched is None
            stale |= feed_stale
            if fetched is not None and (oldest is None or fetched < oldest):
                oldest = fetched
            nights = [date.fromisoformat(n) for n in (row.blocked_nights if row else [])]
            feeds.append(
                {
                    "key": source.key,
                    "unit": source.unit,
                    "scope": source.scope,
                    "room_code": source.room_code,
                    "book_url": source.book_url,
                    "status": row.last_status if row is not None else "never",
                    "last_error": row.last_error if row is not None else None,
                    "fetched_at": fetched.isoformat() if fetched else None,
                    "last_attempt_at": (
                        utc(row.last_attempt_at).isoformat()
                        if row is not None and row.last_attempt_at
                        else None
                    ),
                    "age_seconds": age,
                    "stale": feed_stale,
                    "event_count": row.event_count if row is not None else 0,
                    "blocked_night_count": len(nights),
                    "blocked": night_ranges(nights),
                }
            )
        base.update(
            status="unavailable" if never else ("stale" if stale else "ok"),
            fetched_at=oldest.isoformat() if oldest else None,
            age_seconds=int((now - oldest).total_seconds()) if oldest else None,
            feeds=feeds,
        )
        return base

    async def record_check(
        self,
        session: AsyncSession,
        *,
        business_id: str,
        contact_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
        check: dict[str, Any],
    ) -> AvailabilityCheck | None:
        """Keep `check` (the admin's availability result) as the contact's last check, and
        commit. Returns None, storing nothing, for a result with an unknown status."""
        status = str(check.get("status") or "")
        if status not in CHECK_STATUSES:
            return None
        row = await session.get(AvailabilityCheck, contact_id)
        if row is not None and row.business_id != business_id:
            return None
        if row is None:
            row = AvailabilityCheck(contact_id=contact_id, business_id=business_id)
            session.add(row)
        row.conversation_id = conversation_id
        row.checked_at = self.clock()
        row.status = status
        row.check_in = _date_or_none(check.get("check_in"))
        row.check_out = _date_or_none(check.get("check_out"))
        row.result = _check_result(check)
        await session.commit()
        return row

    async def last_check(
        self, session: AsyncSession, business_id: str, contact_id: uuid.UUID
    ) -> AvailabilityCheck | None:
        """The contact's last check, or None."""
        return (
            await session.execute(
                select(AvailabilityCheck).where(
                    AvailabilityCheck.business_id == business_id,
                    AvailabilityCheck.contact_id == contact_id,
                )
            )
        ).scalar_one_or_none()


def _date_or_none(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v)[:80] for v in value[:20] if isinstance(v, str)]


def _check_result(check: dict[str, Any]) -> dict[str, Any]:
    """The parts of the admin's check that are kept: names, numbers and flags only."""
    party = check.get("party_size")
    age = check.get("data_age_seconds")
    return {
        "free_units": _names(check.get("free_units")),
        "taken_units": _names(check.get("taken_units")),
        "unknown_units": _names(check.get("unknown_units")),
        "nights": check.get("nights") if isinstance(check.get("nights"), int) else None,
        "party_size": party if isinstance(party, int) else None,
        "year_assumed": bool(check.get("year_assumed")),
        "data_status": str(check.get("data_status") or "")[:16] or None,
        "data_age_seconds": age if isinstance(age, int) else None,
    }


async def availability_loop(service: AvailabilityService, interval_seconds: float = 60.0) -> None:
    """Refresh due feeds every `interval_seconds` until cancelled (one feed's due time is
    AVAILABILITY_POLL_SECONDS after its last try)."""
    while True:
        try:
            await service.refresh()
        except Exception:
            logger.exception("availability refresh failed")
        await asyncio.sleep(interval_seconds)
