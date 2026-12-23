"""Room availability and nightly rates from MeruSync's Book Now endpoint: config, fetching,
parsing and the cache (WIZ-49, replacing WIZ-47's calendar feeds).

Purpose:
    Grand Beach Villa's channel manager (MeruSync) has no published API, but its Book Now
    booking page loads every room's allocation, bookings and nightly price for a date range
    from one JSON endpoint, with no login:

        POST https://app.merusync.com/booknow/Home/GetAvailableRooms
        {"Adult": 1, "Child": 0, "NoOfRooms": "1", "RoomId": 0, "SupplierId": "12358",
         "ArrivalDate": "2026-12-16", "DepartureDate": "2026-12-19"}

    This module turns that response into a cached list of taken nights and nightly rates per
    unit (room), so an auto-reply can tell a guest which rooms are free for their dates, and
    what the direct-booking price is, without waiting on MeruSync.

    The response (checked 2026-12-08, see tests/fixtures/merusync/): `lstBookNowRoomDetail`
    is a JSON *string* holding `BookNowRoomRatePlanDetails[]` (one per room: RoomId,
    RoomRatePlanId, RoomName, AdultInPrice, MaxAdult, ExtraAdultPrice and RateDetails[] per
    night with RateDate, TotalAllocation, Booked, StopSell, RoomStopSell) and `InvoiceAddons`,
    another JSON string whose "Accommodation" rows (matched by RoomRatePlanId) hold each
    night's price under a "YYYY.MM.DD" key, as "2596,0.00:...": the number before the first
    comma is the nightly rate in INR. The departure date's key holds "0.00" and is ignored.

    - A night is taken for a unit when TotalAllocation is 0, Booked >= TotalAllocation, or
      StopSell / RoomStopSell is set. A night missing from RateDetails counts as taken (never
      offer a room without data).
    - Full House: MeruSync itself sets Rooms 1 to 6 to allocation 0 on nights the Full House
      is booked, and the Full House to 0 when one of its rooms is booked; Room 7 is separate.
      A "full_house" unit's `covers` (unit keys) repeats that rule here from the Booked counts,
      so a booking still blocks the right units if MeruSync ever stops zeroing them.
    - Config: AVAILABILITY_PROPERTIES (plain JSON, see app.config) gives each business its
      MeruSync supplier id, Book Now link and units: key, unit name, room_id or room_name,
      room_code (R1..R7, as WIZ-48 uses), scope "unit" or "full_house", optional book_url and
      covers. The supplier id is public (it is in the Book Now page), so this is no secret.
      parse_properties() validates it.
    - Fetching: MeruSyncBookNowProvider (the AvailabilityProvider interface) makes ONE POST
      per business per poll, for today up to AVAILABILITY_HORIZON_DAYS ahead, with a timeout
      and retries with backoff. parse_book_now() reads the response defensively: any change of
      shape is a FeedError ("unexpected response"), so the last good copy is kept and goes
      stale, exactly like an HTTP error. A configured unit missing from the response fails on
      its own; the other units are still updated.
    - Cache: AvailabilityService.refresh() fetches every business whose units' last try is
      older than AVAILABILITY_POLL_SECONDS and stores each unit's taken nights and rates in
      availability_feeds (one row per unit) with fetched_at. A failed fetch records the error
      and keeps the last good copy. availability_loop() runs refresh() in the lifespan; reads
      never fetch.
    - Snapshot: snapshot() gives a business's units as JSON for the admin: taken nights as
      date ranges, nightly rates, currency, adults in price, extra adult price, fetched_at,
      data age and whether it is stale (older than AVAILABILITY_STALE_MINUTES, or never
      fetched). The admin decides which units are free and works out the totals.
    - Checks: record_check() keeps each contact's last check for the Chats page.

    The endpoint is undocumented and MeruSync's terms were not checked (WIZ-49 risks): it may
    change without notice, which is why parsing fails closed. No guest data is sent to it.

How it is used:
    app.main builds AvailabilityService (enabled or not) and runs availability_loop when
    AVAILABILITY_ENABLED. The reply worker (app.services.auto_reply) puts snapshot() into the
    POST /internal/replies body and stores the admin's result with record_check().
    app.api.availability serves GET /v1/availability and GET /v1/contacts/{id}/availability-check.

Contents:
    SCOPES, UnitSource, PropertySource, parse_properties(raw): the AVAILABILITY_PROPERTIES config.
    AvailabilityConfig: the AVAILABILITY_* settings.
    BOOK_NOW_URL, book_now_request(...), parse_book_now(data, property, first, last): the endpoint.
    night_ranges(nights): sorted nights as [start, end) ranges.
    FeedError, UnitResult, AvailabilityProvider, MeruSyncBookNowProvider: fetching.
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

SCOPES = ("unit", "full_house")
CURRENCY = "INR"
BOOK_NOW_URL = "https://app.merusync.com/booknow/Home/GetAvailableRooms"
_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SUPPLIER = re.compile(r"^[0-9]{1,12}$")
# A response bigger than this is refused (120 nights of 8 rooms, with descriptions, is
# about 250 KB).
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
RETRY_STATUSES = {429, 500, 502, 503, 504}
UNEXPECTED = "unexpected response"


def _now() -> datetime:
    return datetime.now(UTC)


# ----- Config -----


@dataclass(frozen=True)
class UnitSource:
    """One unit (room, or the whole house) of a business's MeruSync property."""

    business_id: str
    key: str
    unit: str
    room_id: int | None = None
    room_name: str | None = None
    room_code: str | None = None
    scope: str = "unit"
    book_url: str | None = None
    covers: tuple[str, ...] = ()

    def matches(self, room: dict[str, Any]) -> bool:
        """Whether a BookNowRoomRatePlanDetails entry is this unit (by RoomId, else name)."""
        if self.room_id is not None:
            return room.get("RoomId") == self.room_id
        return _norm(room.get("RoomName")) == _norm(self.room_name)


@dataclass(frozen=True)
class PropertySource:
    """One business's MeruSync property: its supplier id, Book Now link and units."""

    business_id: str
    supplier_id: str
    units: tuple[UnitSource, ...]
    book_url: str | None = None


def _norm(value: Any) -> str:
    """A room name compared loosely: "Room1" and "room 1" are the same room."""
    return re.sub(r"\s+", "", str(value or "")).lower()


def _url(value: Any, where: str, name: str) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        raise ValueError(f"{where}: {name} must be an http(s) URL")
    return value


def _parse_unit(business_id: str, item: Any, where: str) -> UnitSource:
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be an object")
    key = item.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        raise ValueError(f"{where}: key must be lower-case letters, digits, - or _")
    unit = item.get("unit")
    if not isinstance(unit, str) or not unit.strip() or len(unit) > 80:
        raise ValueError(f"{where}: unit must be a name of 1 to 80 characters")
    scope = item.get("scope", "unit")
    if scope not in SCOPES:
        raise ValueError(f"{where}: scope must be one of {', '.join(SCOPES)}")
    room_id = item.get("room_id")
    if room_id is not None and (isinstance(room_id, bool) or not isinstance(room_id, int)):
        raise ValueError(f"{where}: room_id must be a whole number")
    room_name = item.get("room_name")
    if room_name is not None and not isinstance(room_name, str):
        raise ValueError(f"{where}: room_name must be a string")
    if room_id is None and not room_name:
        room_name = unit  # match the room by the unit's own name
    room_code = item.get("room_code")
    if room_code is not None and not isinstance(room_code, str):
        raise ValueError(f"{where}: room_code must be a string")
    covers = item.get("covers", [])
    if not isinstance(covers, list) or not all(isinstance(c, str) for c in covers):
        raise ValueError(f"{where}: covers must be a list of unit keys")
    if covers and scope != "full_house":
        raise ValueError(f"{where}: only a full_house unit covers other units")
    return UnitSource(
        business_id=business_id,
        key=key,
        unit=unit.strip(),
        room_id=room_id,
        room_name=room_name,
        room_code=room_code,
        scope=scope,
        book_url=_url(item.get("book_url"), where, "book_url"),
        covers=tuple(covers),
    )


def parse_properties(raw: str) -> dict[str, PropertySource]:
    """AVAILABILITY_PROPERTIES as {business_id: PropertySource}; "" gives {}.

    Raises ValueError naming the business and unit that is wrong.
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"AVAILABILITY_PROPERTIES is not valid JSON (line {exc.lineno})") from None
    if not isinstance(data, dict):
        raise ValueError("AVAILABILITY_PROPERTIES must be a JSON object of business id -> property")
    out: dict[str, PropertySource] = {}
    for business_id, prop in data.items():
        where = f"AVAILABILITY_PROPERTIES[{business_id!r}]"
        if not isinstance(prop, dict):
            raise ValueError(f"{where} must be an object")
        supplier = str(prop.get("supplier_id", "")).strip()
        if not _SUPPLIER.match(supplier):
            raise ValueError(f"{where}: supplier_id must be MeruSync's numeric supplier id")
        items = prop.get("units")
        if not isinstance(items, list) or not items:
            raise ValueError(f"{where}: units must be a non-empty list")
        units = [_parse_unit(business_id, u, f"{where}.units[{n}]") for n, u in enumerate(items)]
        keys = [u.key for u in units]
        for key in keys:
            if keys.count(key) > 1:
                raise ValueError(f"{where}: unit key {key!r} is used twice")
        for unit in units:
            unknown = [c for c in unit.covers if c not in keys or c == unit.key]
            if unknown:
                raise ValueError(f"{where}: {unit.key} covers unknown units {unknown}")
        out[business_id] = PropertySource(
            business_id=business_id,
            supplier_id=supplier,
            units=tuple(units),
            book_url=_url(prop.get("book_url"), where, "book_url"),
        )
    return out


@dataclass(frozen=True)
class AvailabilityConfig:
    """The AVAILABILITY_* settings, with the properties parsed."""

    enabled: bool = False
    properties: dict[str, PropertySource] = field(default_factory=dict)
    poll_seconds: int = 900
    fetch_timeout_seconds: float = 15.0
    fetch_attempts: int = 3
    stale_minutes: int = 45
    horizon_days: int = 120

    @classmethod
    def from_settings(cls, settings: Settings) -> AvailabilityConfig:
        """The config from the API's Settings. Bad AVAILABILITY_PROPERTIES fails at start-up
        when the feature is on (and is ignored when it is off)."""
        properties = (
            parse_properties(settings.availability_properties)
            if settings.availability_enabled
            else {}
        )
        return cls(
            enabled=settings.availability_enabled,
            properties=properties,
            poll_seconds=max(30, settings.availability_poll_seconds),
            fetch_timeout_seconds=max(1.0, settings.availability_fetch_timeout_seconds),
            fetch_attempts=max(1, settings.availability_fetch_attempts),
            stale_minutes=max(1, settings.availability_stale_minutes),
            horizon_days=min(366, max(1, settings.availability_horizon_days)),
        )

    def property(self, business_id: str) -> PropertySource | None:
        """The business's property (None when the feature is off or it has none)."""
        return self.properties.get(business_id) if self.enabled else None

    def units(self, business_id: str) -> tuple[UnitSource, ...]:
        """The business's units (none when the feature is off)."""
        prop = self.property(business_id)
        return prop.units if prop is not None else ()


# ----- Parsing -----


class FeedError(Exception):
    """The endpoint couldn't be reached or read. The message is fixed text."""


@dataclass(frozen=True)
class UnitResult:
    """One unit as fetched: its taken nights, nightly rates and the price terms."""

    nights: frozenset[date]
    rates: dict[date, float] = field(default_factory=dict)
    adults_in_price: int | None = None
    max_adults: int | None = None
    max_capacity: int | None = None
    extra_adult_price: float | None = None
    currency: str = CURRENCY


FetchResult = dict[str, UnitResult | FeedError]


def book_now_request(supplier_id: str, first: date, last: date) -> dict[str, Any]:
    """The GetAvailableRooms body for the nights `first` up to, not including, `last`. One
    adult, so no room is left out for its size; rates are per room for up to AdultInPrice."""
    return {
        "Adult": 1,
        "Child": 0,
        "NoOfRooms": "1",
        "RoomId": 0,
        "SupplierId": supplier_id,
        "ArrivalDate": first.isoformat(),
        "DepartureDate": last.isoformat(),
    }


def _json_field(value: Any) -> Any:
    """A field MeruSync sends as a JSON string (or, defensively, already parsed)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            raise FeedError(UNEXPECTED) from None
    return value


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or value != int(value):
        raise FeedError(UNEXPECTED)
    return int(value)


def _optional_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return value


def _rate(value: Any) -> float | None:
    """The nightly rate in "2596,0.00:0.00:...": the number before the first comma."""
    if not isinstance(value, str):
        return None
    head = value.split(",", 1)[0].strip()
    try:
        amount = float(head)
    except ValueError:
        return None
    if amount <= 0:
        return None
    return int(amount) if amount == int(amount) else round(amount, 2)


def _rates(rows: list[Any], plan_id: Any, first: date, last: date) -> dict[date, float]:
    rates: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("InvoiceAddonsName") != "Accommodation":
            continue
        if str(row.get("RoomRatePlanId")) != str(plan_id):
            continue
        for key, value in row.items():
            try:
                night = datetime.strptime(str(key), "%Y.%m.%d").date()
            except ValueError:
                continue
            amount = _rate(value)
            if first <= night < last and amount is not None:
                rates[night] = amount
    return rates


def _nights(room: dict[str, Any], first: date, last: date) -> tuple[set[date], set[date]]:
    """(taken, booked) nights of one room in [first, last). Nights MeruSync left out are
    taken; `booked` is nights with a booking (Booked > 0), for the Full House rule."""
    details = room.get("RateDetails")
    if not isinstance(details, list):
        raise FeedError(UNEXPECTED)
    seen: set[date] = set()
    taken: set[date] = set()
    booked: set[date] = set()
    for item in details:
        if not isinstance(item, dict):
            raise FeedError(UNEXPECTED)
        try:
            night = date.fromisoformat(str(item.get("RateDate"))[:10])
        except ValueError:
            raise FeedError(UNEXPECTED) from None
        allocation, count = _int(item.get("TotalAllocation")), _int(item.get("Booked"))
        if not first <= night < last:
            continue
        seen.add(night)
        if count > 0:
            booked.add(night)
        stopped = item.get("StopSell") is True or item.get("RoomStopSell") is True
        if allocation <= 0 or count >= allocation or stopped:
            taken.add(night)
    night = first
    while night < last:
        if night not in seen:
            taken.add(night)
        night += timedelta(days=1)
    return taken, booked


def parse_book_now(data: Any, prop: PropertySource, *, first: date, last: date) -> FetchResult:
    """Each configured unit's taken nights and rates in [first, last) from a GetAvailableRooms
    response. Raises FeedError when the response's shape is not the one described in the
    module docstring; a configured unit missing from it gets its own FeedError."""
    if not isinstance(data, dict) or "lstBookNowRoomDetail" not in data:
        raise FeedError(UNEXPECTED)
    detail = _json_field(data["lstBookNowRoomDetail"])
    if not isinstance(detail, dict):
        raise FeedError(UNEXPECTED)
    rooms = detail.get("BookNowRoomRatePlanDetails")
    if not isinstance(rooms, list) or not all(isinstance(r, dict) for r in rooms):
        raise FeedError(UNEXPECTED)
    addons = _json_field(detail.get("InvoiceAddons") or "{}")
    rows = addons.get("InvoiceAddons", []) if isinstance(addons, dict) else None
    if not isinstance(rows, list):
        raise FeedError(UNEXPECTED)

    parsed: dict[str, tuple[set[date], set[date], dict[str, Any]]] = {}
    out: FetchResult = {}
    for unit in prop.units:
        room = next((r for r in rooms if unit.matches(r)), None)
        if room is None:
            out[unit.key] = FeedError("room not in the response")
            continue
        taken, booked = _nights(room, first, last)
        parsed[unit.key] = (taken, booked, room)

    # The Full House rule: a booked Full House night takes its rooms, a booked room night
    # takes the Full House (MeruSync does this itself through the allocations).
    for unit in prop.units:
        if unit.scope != "full_house" or unit.key not in parsed:
            continue
        house_taken, house_booked, _ = parsed[unit.key]
        for key in unit.covers:
            if key in parsed:
                parsed[key][0].update(house_booked)
                house_taken.update(parsed[key][1])

    for key, (taken, _, room) in parsed.items():
        out[key] = UnitResult(
            nights=frozenset(taken),
            rates=_rates(rows, room.get("RoomRatePlanId"), first, last),
            adults_in_price=_whole_or_none(room.get("AdultInPrice")),
            max_adults=_whole_or_none(room.get("MaxAdult")),
            max_capacity=_whole_or_none(room.get("MaxCapacity")),
            extra_adult_price=_optional_number(room.get("ExtraAdultPrice")),
        )
    return out


def _whole_or_none(value: Any) -> int | None:
    try:
        number = _int(value)
    except FeedError:
        return None
    return number if number > 0 else None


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


class AvailabilityProvider(Protocol):
    """Where taken nights and rates come from. MeruSyncBookNowProvider reads MeruSync's Book
    Now endpoint; WIZ-48's own bookings (app.services.bookings.booked_nights) could become a
    second provider."""

    async def fetch(self, prop: PropertySource) -> FetchResult:
        """Each unit's taken nights and rates now. Raises FeedError when nothing came back."""
        ...


class MeruSyncBookNowProvider:
    """POSTs to GetAvailableRooms, with a timeout and retries with backoff."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str = BOOK_NOW_URL,
        timeout: float = 15.0,
        attempts: int = 3,
        backoff_seconds: float = 1.0,
        horizon_days: int = 120,
        today: Callable[[], date] = lambda: _now().date(),
    ) -> None:
        self.http = http
        self.url = url
        self.timeout = timeout
        self.attempts = max(1, attempts)
        self.backoff_seconds = backoff_seconds
        self.horizon_days = horizon_days
        self.today = today

    async def _post(self, body: dict[str, Any]) -> Any:
        try:
            resp = await self.http.post(
                self.url,
                json=body,
                timeout=self.timeout,
                headers={"Accept": "application/json"},
            )
        except httpx.TimeoutException:
            raise FeedError("timed out") from None
        except httpx.HTTPError as exc:
            raise FeedError(f"request failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise FeedError(f"HTTP {resp.status_code}")
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise FeedError("response too large")
        try:
            return resp.json()
        except ValueError:
            raise FeedError(UNEXPECTED) from None

    async def fetch(self, prop: PropertySource) -> FetchResult:
        """The property's units for today up to horizon_days ahead, in one request.
        Timeouts, connection errors, 429 and 5xx are retried up to `attempts` times, waiting
        backoff_seconds, then twice that, and so on."""
        first = self.today()
        last = first + timedelta(days=self.horizon_days)
        body = book_now_request(prop.supplier_id, first, last)
        for attempt in range(1, self.attempts + 1):
            try:
                data = await self._post(body)
                return parse_book_now(data, prop, first=first, last=last)
            except FeedError as exc:
                text = str(exc)
                retry = text == "timed out" or text.startswith("request failed")
                retry |= text.startswith("HTTP ") and int(text[5:]) in RETRY_STATUSES
                if not retry or attempt >= self.attempts:
                    raise
                await asyncio.sleep(self.backoff_seconds * 2 ** (attempt - 1))
        raise FeedError("no attempts")  # pragma: no cover - the loop always returns or raises


# ----- The cache -----


def _amount(value: Any) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


class AvailabilityService:
    """Keeps every configured unit's taken nights and rates in availability_feeds (see the
    module docstring)."""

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
        """Fetch the properties (of one business, or all) whose units' last try is older than
        the poll interval (all of them with force). Returns how many units were updated."""
        if not self.config.enabled:
            return 0
        businesses = [business_id] if business_id else list(self.config.properties)
        ok = 0
        for business in businesses:
            prop = self.config.property(business)
            if prop is None:
                continue
            if not force and not await self._due(prop):
                continue
            ok += await self._refresh_one(prop)
        return ok

    async def _due(self, prop: PropertySource) -> bool:
        async with self.sessionmaker() as session:
            rows = (
                await session.execute(
                    select(AvailabilityFeed.feed_key, AvailabilityFeed.last_attempt_at).where(
                        AvailabilityFeed.business_id == prop.business_id
                    )
                )
            ).all()
        tried = {key: at for key, at in rows if at is not None}
        if any(unit.key not in tried for unit in prop.units):
            return True
        oldest = min(utc(tried[unit.key]) for unit in prop.units)
        return self.clock() - oldest >= timedelta(seconds=self.config.poll_seconds)

    async def _refresh_one(self, prop: PropertySource) -> int:
        started = self.clock()
        results: FetchResult = {}
        error = ""
        try:
            results = await self.provider.fetch(prop)
        except FeedError as exc:
            error = str(exc)[:200]
        except Exception as exc:  # noqa: BLE001 - one broken property never stops the others
            error = f"unexpected error ({type(exc).__name__})"
        ok = 0
        async with self.sessionmaker() as session:
            with session.no_autoflush:
                for unit in prop.units:
                    result = results.get(unit.key) if not error else None
                    unit_error = (
                        error
                        or (str(result)[:200] if isinstance(result, FeedError) else "")
                        or ("" if result is not None else "room not in the response")
                    )
                    row = await session.get(AvailabilityFeed, (prop.business_id, unit.key))
                    if row is None:
                        row = AvailabilityFeed(
                            business_id=prop.business_id,
                            feed_key=unit.key,
                            blocked_nights=[],
                            nightly_rates={},
                            currency=CURRENCY,
                            last_status="never",
                            consecutive_failures=0,
                        )
                        session.add(row)
                    row.last_attempt_at = started
                    if isinstance(result, UnitResult):
                        row.blocked_nights = sorted(n.isoformat() for n in result.nights)
                        row.nightly_rates = {
                            n.isoformat(): amount for n, amount in sorted(result.rates.items())
                        }
                        row.currency = result.currency
                        row.adults_in_price = result.adults_in_price
                        row.max_adults = result.max_adults
                        row.max_capacity = result.max_capacity
                        row.extra_adult_price = result.extra_adult_price
                        row.fetched_at = started
                        row.last_status = "ok"
                        row.last_error = None
                        row.consecutive_failures = 0
                        ok += 1
                    else:
                        row.last_status = "error"
                        row.last_error = unit_error
                        row.consecutive_failures = (row.consecutive_failures or 0) + 1
            try:
                await session.commit()
            except IntegrityError:  # another API task inserted the rows first; it has fresh data
                await session.rollback()
        extra = {"business_id": prop.business_id, "units": len(prop.units), "updated": ok}
        if error:
            logger.warning("availability fetch failed", extra={**extra, "error": error})
        elif ok < len(prop.units):
            logger.warning("availability fetch missed some units", extra=extra)
        else:
            logger.info("availability fetched", extra=extra)
        return ok

    async def snapshot(self, session: AsyncSession, business_id: str) -> dict[str, Any]:
        """The business's units as JSON for the admin (see app.schemas.availability).

        status: not_configured (feature off or no property), ok, stale (some unit is older
        than AVAILABILITY_STALE_MINUTES) or unavailable (some unit has never been fetched).
        known_until (WIZ-79) is the end of the nights fetched, from the oldest fetch: nights
        from then on are unknown, not free.
        """
        now = self.clock()
        prop = self.config.property(business_id)
        base: dict[str, Any] = {
            "enabled": self.config.enabled,
            "status": "not_configured",
            "source": "merusync",
            "generated_at": now.isoformat(),
            "stale_after_minutes": self.config.stale_minutes,
            "book_url": prop.book_url if prop is not None else None,
            "fetched_at": None,
            "age_seconds": None,
            "known_until": None,
            "feeds": [],
        }
        if prop is None:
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
        for unit in prop.units:
            row = rows.get(unit.key)
            fetched = utc(row.fetched_at) if row is not None and row.fetched_at else None
            age = int((now - fetched).total_seconds()) if fetched else None
            unit_stale = fetched is None or now - fetched > stale_after
            never |= fetched is None
            stale |= unit_stale
            if fetched is not None and (oldest is None or fetched < oldest):
                oldest = fetched
            nights = [date.fromisoformat(n) for n in (row.blocked_nights if row else [])]
            rates = {
                str(k): v
                for k, v in ((row.nightly_rates or {}) if row is not None else {}).items()
                if _amount(v) is not None
            }
            feeds.append(
                {
                    "key": unit.key,
                    "unit": unit.unit,
                    "scope": unit.scope,
                    "covers": list(unit.covers),
                    "room_code": unit.room_code,
                    "book_url": unit.book_url or prop.book_url,
                    "status": row.last_status if row is not None else "never",
                    "last_error": row.last_error if row is not None else None,
                    "fetched_at": fetched.isoformat() if fetched else None,
                    "last_attempt_at": (
                        utc(row.last_attempt_at).isoformat()
                        if row is not None and row.last_attempt_at
                        else None
                    ),
                    "age_seconds": age,
                    "stale": unit_stale,
                    "blocked_night_count": len(nights),
                    "blocked": night_ranges(nights),
                    "currency": (row.currency if row is not None else None) or CURRENCY,
                    "adults_in_price": row.adults_in_price if row is not None else None,
                    "max_adults": row.max_adults if row is not None else None,
                    "capacity": row.max_capacity if row is not None else None,
                    "extra_adult_price": (
                        _amount(row.extra_adult_price) if row is not None else None
                    ),
                    "rates": rates,
                }
            )
        base.update(
            status="unavailable" if never else ("stale" if stale else "ok"),
            fetched_at=oldest.isoformat() if oldest else None,
            age_seconds=int((now - oldest).total_seconds()) if oldest else None,
            known_until=(
                (oldest.date() + timedelta(days=self.config.horizon_days)).isoformat()
                if oldest
                else None
            ),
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


def _prices(value: Any) -> dict[str, float]:
    """Unit name -> quoted total, numbers only."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, float] = {}
    for name, amount in list(value.items())[:20]:
        if isinstance(name, str) and _amount(amount) is not None and amount >= 0:
            out[name[:80]] = amount
    return out


def _check_result(check: dict[str, Any]) -> dict[str, Any]:
    """The parts of the admin's check that are kept: names, numbers and flags only."""
    party = check.get("party_size")
    age = check.get("data_age_seconds")
    currency = check.get("currency")
    return {
        "free_units": _names(check.get("free_units")),
        "taken_units": _names(check.get("taken_units")),
        "unknown_units": _names(check.get("unknown_units")),
        "prices": _prices(check.get("prices")),
        "currency": currency[:8] if isinstance(currency, str) and currency else None,
        "price_from": bool(check.get("price_from")),
        "nights": check.get("nights") if isinstance(check.get("nights"), int) else None,
        "party_size": party if isinstance(party, int) else None,
        "year_assumed": bool(check.get("year_assumed")),
        "data_status": str(check.get("data_status") or "")[:16] or None,
        "data_age_seconds": age if isinstance(age, int) else None,
    }


async def availability_loop(service: AvailabilityService, interval_seconds: float = 60.0) -> None:
    """Refresh due properties every `interval_seconds` until cancelled (a property is due
    AVAILABILITY_POLL_SECONDS after its last try)."""
    while True:
        try:
            await service.refresh()
        except Exception:
            logger.exception("availability refresh failed")
        await asyncio.sleep(interval_seconds)
