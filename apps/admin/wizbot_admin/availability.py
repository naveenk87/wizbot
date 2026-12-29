"""Room availability and prices in replies: dates from the chat, the free-room check and the
prompt block (WIZ-47, WIZ-49, WIZ-53).

Purpose:
    services/api caches each room's taken nights and nightly rates from MeruSync's Book Now
    endpoint (app.services.availability there) and sends them with each reply (`availability` in POST /internal/replies);
    the Ask page fetches the same snapshot from GET /v1/availability. This module turns that
    into what the answer prompt needs, as a fixed step rather than a model tool call:

    1. Gate: looks_like_availability() is a cheap word check (available, free, book, nights,
       check-in, dates...), so ordinary questions never pay for step 2. While the last few
       turns were about availability, every follow-up passes (WIZ-53: "4 adults and 1
       child", "Room 1 and 2") and the extract model decides.
    2. Dates: extract_stay() asks the "extract" model (one small call, logged in the LLM call
       log with source "availability") for check-in, check-out or nights, party size and
       whether the guest said the year, as JSON, from the message, the last few turns and the
       customer summary's stay. WIZ-53: also adults, children and the rooms the guest chose,
       named from our room list (given in the prompt). resolve_stay() then checks it: no
       past dates, check-out after check-in, at most AVAILABILITY_MAX_NIGHTS.
       WIZ-79 (Naveen): a check-in AVAILABILITY_MAX_MONTHS_AHEAD (3) calendar months or more
       from today is "too_far_ahead": the reply is TOO_FAR_AHEAD (someone from the team will
       get back to them), before any check or question, and auto-replies stay on. So is a stay
       that ends after the last night services/api has data for (the snapshot's known_until),
       which must never look free.
    3. Check: check_stay() works out which units are free. A unit is free when none of the
       nights from check-in up to, not including, check-out is taken in its own data.
       services/api already applies the Full House rule (a Full House booking takes Rooms 1
       to 6, a booked room takes the Full House; Room 7 is separate), so every unit, Full
       House included, is checked on its own nights. Missing or stale data (services/api
       marks data older than AVAILABILITY_STALE_MINUTES) in every unit gives "unconfirmed":
       answer_question then returns availability_unconfirmed without a model call and
       services/api sends the fallback ("we'll get back to you shortly"). A single stale unit
       is only left out ("could not be checked").
       Price: for each free unit, quote() adds up its nightly rates for the guest's nights
       (the direct booking-engine rate for up to adults_in_price adults) and, when the party
       size is known and fits the unit, extra_adult_price per extra adult per night. With no
       party size, or a party too big for one unit, the total is a "from" price. No price
       when any night has no rate.
       Party (WIZ-79, Naveen): party_fit() compares everyone coming, children included, with
       what all the free rooms take together. A party that can't fit gets party_too_big_message()
       at once, instead of any question, room list or price; when stale data or a missing
       capacity means we can't be sure, party_unsure_message() (the team will confirm).
       Chosen rooms (WIZ-53): _choose() matches the guest's rooms to our units, and
       split_adults() puts the adults in them (included places first, then extra beds up to
       max_adults). The Choice is quoted (each room's adults and total, and the sum), or says
       what is missing: the number of adults, rooms that aren't free, too many adults for
       the rooms, or a night with no rate.
    4. Block: availability_block() renders the <availability> block for the answer prompt:
       the dates, the party, the free units with their sizes, the taken ones, and how old the
       data is; or a note to ask for the dates. WIZ-53 (Naveen): no prices until the guest
       has chosen rooms; the reply describes the free rooms from the knowledge base
       (answering adds their names to the retrieval query) and helps the guest choose. Once
       they have, the block gives the split, each room's price and Book Now link, and the
       total. answer_prompt.yaml's rule 9 says to use only this block for availability and
       prices, never to promise or hold a room, to say "subject to confirmation on booking",
       and to quote only the amounts the block gives. Admin pages still show every free
       unit's price (FreeUnit.total) for the team. WIZ-54 (Naveen): before any of that, a
       chat check with no party size, or with only a check-in date, has `needs` set
       (needs_for()), and the block lists nothing and asks for just those details (how
       many people; one night or the check-out date). The Ask page's test dates skip it.
       WIZ-73 (Naveen): the date is checked first. `needs` is set only when something is
       free; a single date with nothing free gets fully_booked_message() and no questions.
       WIZ-74 (Naveen): the party, once said, is kept: the summary's party goes in the
       extract prompt and fills a party the extract missed (remembered_party()), so "How many
       people?" is never asked again. A party over 2 with no adults/children split gets one
       "all adults, or is there a child?" ask (a third adult needs an extra bed).

    No guest data goes to MeruSync: services/api reads it with no guest details. The check
    that is kept (Availability.to_json, stored by services/api for the Chats panel and in
    knowledge_questions.availability) holds dates, unit names and numbers only.

How it is used:
    routers/internal.py and routers/ask.py call availability_for(...) and pass the result to
    answering.answer_question(availability=...). On WhatsApp replies routers/internal.py
    first calls read_stay(...) for every message (WIZ-75: the guest details) and passes the
    result to availability_for(stay=...), so there is one extract call per reply. routers/availability.py shows the units.

Contents:
    STATUSES: free, none_free, unconfirmed, dates_needed, too_far_ahead.
    AvailabilityConfig: AVAILABILITY_ENABLED, _TIMEZONE, _EXTRACT_TIMEOUT_SECONDS, _MAX_NIGHTS,
        _MAX_MONTHS_AHEAD.
    add_months(day, months), TOO_FAR_AHEAD: the far-date limit and its reply (WIZ-79).
    party_fit(...), party_too_big_message(check), party_unsure_message(check): a party the
        free rooms can't take (WIZ-79).
    free_rooms_message(check): the free-rooms reply (WIZ-68); available_rooms_message(check):
        the same when the guest asked which rooms are available (WIZ-80, check.list_rooms).
    looks_like_availability(question, history): the gate.
    StayRequest, load_prompt(), build_extract_messages(...), extract_stay(...),
        resolve_stay(data, today, max_nights): reading the dates.
    FreeUnit, quote(unit, check_in, check_out, party_size): a free unit and its price.
    ChosenRoom, Choice, CHOICE_STATUSES, split_adults(units, adults): the guest's rooms.
    Availability, check_stay(snapshot, check_in, check_out, ...): the check.
    money(amount, currency): "5,192 INR".
    availability_block(check): the prompt block.
    availability_for(...): steps 1 to 3 together (stay=NOT_READ: read the message itself).
    snapshot_units(snapshot), read_stay(...), NOT_READ: the reply's one extract call (WIZ-75).
    needs_for(party, one_night_assumed, adults), NEED_WORDS: what to ask first (WIZ-54, WIZ-74).
    remembered_party(stay, customer, guest): the guest details' or summary's party when the chat no longer shows it.
    fully_booked_message(check), FULLY_BOOKED: the reply for a full single date (WIZ-73).
    today_in(timezone): today's date at the property.
    DateError, parse_dates(check_in, check_out, max_nights): dates typed by an admin.
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .ai.call_log import llm_call_context
from .ai.llm import LLMError
from .ai.registry import ModelConfigError
from .customer_summary import CustomerSummary
from .guest_details import GuestDetails
from .prompting import THINK, clean, invoke_with_timeout

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .ai.registry import ModelRegistry
    from .config import Settings

log = logging.getLogger("wizbot_admin.availability")

PROMPT_FILE = Path(__file__).parent / "ai" / "availability_prompt.yaml"
STATUSES = ("free", "none_free", "unconfirmed", "dates_needed", "too_far_ahead")
EXTRACT_TASK = "extract"
HISTORY_TURNS = 6
FOLLOW_UP_TURNS = 4  # WIZ-53: turns that keep a chat "about availability" for follow-ups
_JSON_OBJECT = re.compile(r"\{.*\}", re.S)

_MONTHS = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
# Words that ask about availability or booking.
_INTENT = re.compile(
    r"\b(?:availab\w*|vacan\w*|free|book\w*|reserv\w*|nights?|check[\s-]?in|check[\s-]?out|"
    r"stay(?:ing)?|rooms?|full\s*house|dates?|open)\b",
    re.I,
)
# Something that looks like a date or a stay length (a follow-up giving the dates).
_DATEISH = re.compile(
    rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?[\s/.-]*(?:{_MONTHS})|(?:{_MONTHS})[\s/.-]*\d{{1,2}}|"
    r"\d{1,2}[/.-]\d{1,2}(?:[/.-]\d{2,4})?|tonight|tomorrow|weekend|"
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|"
    r"sat(?:urday)?|sun(?:day)?|\d+\s*nights?)\b",
    re.I,
)


@dataclass(frozen=True)
class AvailabilityConfig:
    """The admin's AVAILABILITY_* settings."""

    enabled: bool = False
    timezone: str = "Europe/London"
    extract_timeout_seconds: float = 15.0
    max_nights: int = 30
    max_months_ahead: int = 3  # WIZ-79: a check-in this far ahead goes to the team

    @classmethod
    def from_settings(cls, settings: Settings) -> AvailabilityConfig:
        """From Settings (AVAILABILITY_ENABLED and friends)."""
        return cls(
            enabled=settings.availability_enabled,
            timezone=settings.availability_timezone,
            extract_timeout_seconds=max(1.0, settings.availability_extract_timeout_seconds),
            max_nights=max(1, settings.availability_max_nights),
            max_months_ahead=max(1, settings.availability_max_months_ahead),
        )


class DateError(ValueError):
    """Typed dates (the Ask page's test dates, the Availability page's check) to fix."""


def parse_dates(check_in: str, check_out: str, max_nights: int = 30) -> tuple[date, date]:
    """(check-in, check-out) from ISO date strings typed by an admin; DateError on a
    mistake (not dates, check-out not after check-in, more than `max_nights`)."""
    try:
        start = date.fromisoformat(str(check_in).strip())
        end = date.fromisoformat(str(check_out).strip())
    except ValueError:
        raise DateError("Enter both dates, like 2026-12-12.") from None
    if end <= start:
        raise DateError("Check-out must be after check-in.")
    if (end - start).days > max_nights:
        raise DateError(f"Check at most {max_nights} nights at a time.")
    return start, end


def today_in(timezone: str, now: datetime | None = None) -> date:
    """Today's date in `timezone` (UTC when the name is unknown)."""
    zone: Any
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown AVAILABILITY_TIMEZONE %r, using UTC", timezone)
        zone = UTC
    return (now or datetime.now(UTC)).astimezone(zone).date()


def add_months(day: date, months: int) -> date:
    """`day` some calendar months later (30 November + 3 is 28 or 29 February)."""
    years, month = divmod(day.month - 1 + months, 12)
    year = day.year + years
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, min(day.day, last))


def looks_like_availability(question: str, history: Sequence[Any] = ()) -> bool:
    """Whether the message may be about availability: an availability word in it, a date in
    it while one of the last few customer turns had an availability word, or (WIZ-53) any
    follow-up while the last few turns, ours or the guest's, were about availability, such as
    "4 adults and 1 child" or "Room 1 and Room 2". The extract model then decides."""
    if _INTENT.search(question):
        return True
    turns = [t for t in history if str(getattr(t, "text", "") or "").strip()]
    if _DATEISH.search(question):
        recent = [t for t in turns if getattr(t, "role", "") == "customer"][-3:]
        if any(_INTENT.search(str(t.text or "")) for t in recent):
            return True
    return any(_INTENT.search(str(t.text or "")) for t in turns[-FOLLOW_UP_TURNS:])


# ----- Reading the dates -----


@dataclass(frozen=True)
class StayRequest:
    """What the guest asked for, after checking. Dates are None when not (validly) given."""

    about_availability: bool
    check_in: date | None = None
    check_out: date | None = None
    party_size: int | None = None
    year_assumed: bool = False
    one_night_assumed: bool = False  # WIZ-51: only a check-in was given
    adults: int | None = None  # WIZ-53
    children: int | None = None
    rooms: tuple[str, ...] = ()  # the rooms the guest chose, as the model named them
    detail: str = ""  # why dates were thrown away, for the log only
    # WIZ-79: the upcoming check-in as read, kept even when the stay was thrown away (too many
    # nights, check-out not after check-in), so a far-off date is still recognised.
    asked_check_in: date | None = None
    # WIZ-75: the guest's name and their whole current list of special requests (None: not
    # said), read in the same call for the Guest details section.
    name: str | None = None
    special_requests: tuple[str, ...] | None = None

    @property
    def nights(self) -> int | None:
        """Nights between check-in and check-out, when both are known."""
        if self.check_in and self.check_out:
            return (self.check_out - self.check_in).days
        return None


@lru_cache(maxsize=1)
def load_prompt() -> dict[str, str]:
    """The system and user templates from ai/availability_prompt.yaml."""
    data = yaml.safe_load(PROMPT_FILE.read_text(encoding="utf-8"))
    return {"system": data["system"].strip(), "user": data["user"].strip()}


def _guest_lines(guest: Any) -> str:
    """WIZ-75: the stored guest details for the extract prompt, one <guest> line, so the
    model keeps them (and the rooms and requests) past HISTORY_TURNS until the guest changes
    them."""
    details = GuestDetails.coerce(guest)
    if details is None or details.is_blank():
        return ""
    parts = []
    for name in ("name", "check_in", "check_out", "nights", "adults", "children", "party_size"):
        value = getattr(details, name)
        if value is not None:
            parts.append(f"{name} {value.isoformat() if isinstance(value, date) else value}")
    if details.selected_rooms:
        parts.append(f"rooms {', '.join(details.selected_rooms)}")
    if details.special_requests:
        parts.append(f"special requests {'; '.join(details.special_requests)}")
    return f"<guest>Details given earlier: {clean(', '.join(parts))}</guest>\n"


def _stay_line(customer: Any, guest: Any = None) -> str:
    """The extract prompt's lines on what is already known: the stored guest details
    (WIZ-75) when the caller has them, else the summary's stay and (WIZ-74) party."""
    if guest is not None:
        return _guest_lines(guest)
    summary = CustomerSummary.coerce(customer)
    if summary is None:
        return ""
    stay = summary.stay
    lines = []
    if stay is not None:
        lines.append(_stay_text(stay))
    party = summary.party_text()
    if party:
        lines.append(f"<customer>Party mentioned earlier: {clean(party)}</customer>\n")
    return "".join(line for line in lines if line)


def _stay_text(stay: Any) -> str:
    parts = []
    if stay.check_in:
        parts.append(f"check-in {stay.check_in}")
    if stay.check_out:
        parts.append(f"check-out {stay.check_out}")
    if stay.nights:
        parts.append(f"{stay.nights} nights")
    if not parts:
        return ""
    return f"<customer>Stay mentioned earlier: {clean(', '.join(parts))}</customer>\n"


def build_extract_messages(
    question: str,
    history: Sequence[Any],
    customer: Any,
    today: date,
    units: Sequence[str] = (),
    guest: Any = None,
) -> list[tuple[str, str]]:
    """The extract prompt: rules, then today's date, our room names (WIZ-53, from the
    admin's own config), what is already known (the stored guest details, WIZ-75, else the
    summary's stay and party), the last HISTORY_TURNS turns and the message (guest text
    defused with prompting.clean)."""
    prompt = load_prompt()
    turns = [t for t in history if str(getattr(t, "text", "") or "").strip()][-HISTORY_TURNS:]
    lines = []
    for turn in turns:
        who = "guest" if turn.role == "customer" else "us"
        lines.append(f'<message from="{who}">{clean(" ".join(str(turn.text).split()))}</message>')
    history_text = ("Earlier messages:\n" + "\n".join(lines) + "\n") if lines else ""
    user = (
        prompt["user"]
        .replace("{today}", today.strftime("%A %-d %B %Y"))
        .replace("{rooms}", ", ".join(clean(u) for u in units) or "(none listed)")
        .replace("{stay}", _stay_line(customer, guest))
        .replace("{history}", history_text)
        .replace("{message}", clean(" ".join(question.split())))
    )
    return [("system", prompt["system"]), ("human", user)]


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _whole(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = int(value)
    return number if low <= number <= high and number == value else None


def _next_year(day: date) -> date:
    """The same day a year later (29 February becomes 28 February)."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def resolve_stay(data: dict[str, Any], today: date, max_nights: int = 30) -> StayRequest:
    """The model's JSON as a checked StayRequest.

    Check-out comes from check_out, else check_in + nights, else (WIZ-51: one date, as in
    "availability on 15th Dec") check_in + 1 night, flagged one_night_assumed. With no year
    given (year_stated false), a past date moves on a year (WIZ-56: the nearest upcoming
    one, never asked about). Dates are dropped (so the guest is asked) when check-in is in the past, check-out isn't after
    check-in, or the stay is longer than `max_nights`. How far ahead is too far is
    availability_for()'s business (WIZ-79); asked_check_in keeps the date for it.
    """
    about = bool(data.get("about_availability"))
    adults = _whole(data.get("adults"), 1, 100)
    children = _whole(data.get("children"), 0, 100)
    party = _whole(data.get("party_size"), 1, 100)
    if adults is not None:
        party = adults + (children or 0)
    raw_rooms = data.get("rooms") if isinstance(data.get("rooms"), list) else []
    rooms = tuple(str(r).strip()[:60] for r in raw_rooms if isinstance(r, str) and r.strip())
    check_in = _parse_date(data.get("check_in"))
    check_out = _parse_date(data.get("check_out"))
    nights = _whole(data.get("nights"), 1, 366)
    one_night = False
    if check_in and not check_out and nights:
        check_out = check_in + timedelta(days=nights)
    elif check_in and not check_out:
        check_out, one_night = check_in + timedelta(days=1), True
    year_assumed = not bool(data.get("year_stated", True))
    if year_assumed and check_in and check_out and check_in < today:
        # WIZ-56 (Naveen): no year given means the nearest upcoming one, never a past date.
        check_in, check_out = _next_year(check_in), _next_year(check_out)
    name = data.get("name") if isinstance(data.get("name"), str) else None
    raw_requests = data.get("special_requests")
    requests = (
        tuple(str(r).strip()[:200] for r in raw_requests if isinstance(r, str) and r.strip())[:10]
        if isinstance(raw_requests, list)
        else None
    )
    base = StayRequest(
        about,
        party_size=party,
        adults=adults,
        children=children,
        rooms=rooms[:10],
        name=" ".join(name.split())[:200] or None if name else None,
        special_requests=requests,
    )
    if check_in is None or check_out is None:
        return base
    if check_in < today:
        return replace(base, detail="check-in in the past")
    base = replace(base, asked_check_in=check_in)
    if check_out <= check_in:
        return replace(base, detail="check-out not after check-in")
    if (check_out - check_in).days > max_nights:
        return replace(base, detail="stay longer than the maximum")
    return replace(
        base,
        check_in=check_in,
        check_out=check_out,
        year_assumed=year_assumed,
        one_night_assumed=one_night,
    )


def extract_stay(
    question: str,
    history: Sequence[Any],
    customer: Any,
    *,
    llm: ChatModel,
    today: date,
    timeout: float = 15.0,
    max_nights: int = 30,
    units: Sequence[str] = (),
    guest: Any = None,
) -> StayRequest | None:
    """Ask the extract model for the stay; None when the model fails or its reply isn't JSON
    (the reply then goes ahead without availability). `guest` (WIZ-75) is the stored guest
    details, given to the model as what is already known."""
    messages = build_extract_messages(question, history, customer, today, units, guest)
    try:
        with llm_call_context(source="availability"):
            reply = invoke_with_timeout(llm, messages, timeout, name="availability")
    except (TimeoutError, LLMError) as exc:
        log.warning("availability dates not read: %s", type(exc).__name__)
        return None
    match = _JSON_OBJECT.search(THINK.sub("", reply or ""))
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        log.warning("availability dates not read: the reply is not a JSON object")
        return None
    return resolve_stay(data, today, max_nights)


# ----- The check -----


@dataclass(frozen=True)
class FreeUnit:
    """A unit free for the dates, where to book it, and its total for the stay."""

    name: str
    book_url: str | None = None
    total: float | None = None  # None: some night has no rate, so no price is given
    currency: str = "INR"
    price_from: bool = False  # party size unknown or too big for one unit: a "from" price
    adults_in_price: int | None = None  # WIZ-53: for the block's room sizes
    max_adults: int | None = None
    capacity: int | None = None  # WIZ-79: the most people, adults and children


@dataclass(frozen=True)
class ChosenRoom:
    """One room the guest chose, the adults put in it and its total for the stay (WIZ-53)."""

    name: str
    adults: int
    total: float | None
    book_url: str | None = None
    # WIZ-60 (Naveen): extra beds in this room (adults over adults_in_price) and the price
    # of one extra bed per night; both are already in `total`.
    extra_beds: int = 0
    extra_bed_price: float | None = None


CHOICE_STATUSES = ("quoted", "adults_needed", "too_many_adults", "not_free", "no_price")


@dataclass(frozen=True)
class Choice:
    """The rooms the guest chose and what happens next (WIZ-53).

    quoted: every chosen room is free and priced, with the adults split between them.
    adults_needed: the number of adults isn't known, so there is no price yet.
    too_many_adults: the chosen rooms take at most `capacity` adults.
    not_free: some chosen rooms (`not_free`) are taken or couldn't be checked.
    no_price: some night of a chosen room has no rate.
    """

    status: str
    rooms: tuple[ChosenRoom, ...] = ()
    not_free: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()  # names the guest used that are not our rooms
    capacity: int | None = None
    currency: str = "INR"

    @property
    def total(self) -> float | None:
        """The whole quote, when every room has a price."""
        if self.status != "quoted" or any(r.total is None for r in self.rooms):
            return None
        return sum(r.total or 0 for r in self.rooms)

    def to_json(self) -> dict[str, Any]:
        """Names and numbers only."""
        return {
            "status": self.status,
            "rooms": [{"name": r.name, "adults": r.adults, "total": r.total} for r in self.rooms],
            "not_free": list(self.not_free),
            "unmatched": list(self.unmatched),
            "capacity": self.capacity,
            "total": self.total,
            "currency": self.currency,
        }


def _key(name: str) -> str:
    """A room name for matching: "Room 1", "room1" and "ROOM-1" are the same room."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def split_adults(units: Sequence[dict[str, Any]], adults: int) -> list[int] | None:
    """How many adults go in each chosen unit, or None when they don't fit.

    Each unit is filled up to adults_in_price first (in turn, so the party is spread out),
    then extra adults go where the extra-adult price is lowest, up to max_adults."""
    base = [int(_number(u.get("adults_in_price")) or 0) for u in units]
    cap = [int(_number(u.get("max_adults")) or b or 99) for u, b in zip(units, base, strict=True)]
    base = [b or c for b, c in zip(base, cap, strict=True)]
    if adults > sum(cap):
        return None
    alloc = [0] * len(units)
    left = adults
    while left:
        under = [i for i in range(len(units)) if alloc[i] < base[i]]
        if under:
            i = min(under, key=lambda n: (alloc[n], n))
        else:
            spare = [i for i in range(len(units)) if alloc[i] < cap[i]]
            i = min(
                spare,
                key=lambda n: (_number(units[n].get("extra_adult_price")) or 0, alloc[n], n),
            )
        alloc[i] += 1
        left -= 1
    return alloc


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return value


def quote(
    unit: dict[str, Any], check_in: date, check_out: date, party_size: int | None = None
) -> tuple[float | None, bool]:
    """(total, is a "from" price) for staying in `unit` (a snapshot feed) from check_in to
    check_out. The total is the sum of the nightly rates, plus extra_adult_price per adult
    over adults_in_price per night when the party size is known and fits the unit (at most
    max_adults). None when a night has no rate."""
    rates = unit.get("rates") if isinstance(unit.get("rates"), dict) else {}
    total: float = 0
    night = check_in
    while night < check_out:
        rate = _number(rates.get(night.isoformat()))
        if not rate:
            return None, False
        total += rate
        night += timedelta(days=1)
    nights = (check_out - check_in).days
    included = _number(unit.get("adults_in_price"))
    most = _number(unit.get("max_adults"))
    extra = _number(unit.get("extra_adult_price"))
    if party_size is None:
        return total, True
    if most and party_size > most:
        return total, True
    if included and party_size > included:
        if extra is None:
            return total, True
        total += (party_size - included) * extra * nights
    return total, False


DISCOUNT_OFF = 200  # WIZ-58 (Naveen): a discount ask takes 200 off the total...
PRICE_STEP = 100  # ...then rounds it down to the nearest 100


def discounted_total(total: float) -> float:
    """The total offered when the guest asks for a discount (WIZ-58): `total` minus
    DISCOUNT_OFF, rounded down to a whole PRICE_STEP. 11,912 -> 11,712 -> 11,700."""
    less = max(total - DISCOUNT_OFF, 0)
    return float(int(less // PRICE_STEP) * PRICE_STEP)


DEPOSIT_SHARE = 0.20  # WIZ-59 (Naveen): the discounted rate needs a 20% deposit...
DEPOSIT_STEP = 500  # ...rounded up to the nearest 500


def round_down_50(amount: float) -> float:
    """WIZ-70 (Naveen): every price we quote is rounded down to the nearest 50."""
    return float(int(amount // 50) * 50)


def deposit_for(total: float) -> float:
    """The deposit to transfer for a discounted total (WIZ-59): DEPOSIT_SHARE of it, rounded
    up to a whole DEPOSIT_STEP. 11,700 -> 2,340 -> 2,500."""
    share = round(total * DEPOSIT_SHARE, 2)
    steps = -(-share // DEPOSIT_STEP)  # ceiling
    return float(int(steps) * DEPOSIT_STEP)


def money(amount: float, currency: str = "INR") -> str:
    """An amount for people: "5,192 INR", "5,192.50 INR"."""
    text = f"{amount:,.0f}" if float(amount).is_integer() else f"{amount:,.2f}"
    return f"{text} {currency}"


@dataclass(frozen=True)
class Availability:
    """One availability check: what was asked, what is free, and how old the data is."""

    status: str
    check_in: date | None = None
    check_out: date | None = None
    party_size: int | None = None
    year_assumed: bool = False
    one_night_assumed: bool = False
    free: tuple[FreeUnit, ...] = ()
    adults: int | None = None  # WIZ-53
    children: int | None = None
    choice: Choice | None = None  # the rooms the guest chose, when they have
    # WIZ-54: details to ask for before saying what is free: "party", "nights".
    needs: tuple[str, ...] = ()
    # WIZ-79: "" when the party fits the free rooms (or isn't known), "too_big" when it can't,
    # "unsure" when a room's data or capacity is missing so we can't say. free_capacity is what
    # the free rooms are known to take together.
    party_fit: str = ""
    free_capacity: int | None = None
    taken: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()  # units whose own data is stale or missing: not checked
    book_url: str | None = None  # the property's own Book Now link, when there is one
    # WIZ-64: the room catalog link from the business's knowledge (knowledge.catalog_link),
    # added by answer_question when the reply lists the free rooms.
    catalog_url: str | None = None
    # WIZ-80: the guest asked which rooms are available (answering.asks_which_rooms), set by
    # answer_question: the reply then names the free rooms, or says they all are.
    list_rooms: bool = False
    # WIZ-78: the "Booking full message" from the business's knowledge
    # (knowledge.booking_full_message), added by answer_question when nothing is free.
    full_message: str | None = None
    # WIZ-68: units that are the whole property (scope full_house), never named in the
    # free-rooms message: free only when every room is, booked whenever any room is.
    whole_units: tuple[str, ...] = ()
    data_status: str | None = None
    fetched_at: datetime | None = None
    data_age_seconds: int | None = None
    source: str = "chat"  # chat (read by the model) or test (dates typed on the Ask page)

    @property
    def nights(self) -> int | None:
        """Nights between check-in and check-out, when both are known."""
        if self.check_in and self.check_out:
            return (self.check_out - self.check_in).days
        return None

    def to_json(self) -> dict[str, Any]:
        """The check as kept by services/api and knowledge_questions: no guest text."""
        priced = [u for u in self.free if u.total is not None]
        return {
            "status": self.status,
            "check_in": self.check_in.isoformat() if self.check_in else None,
            "check_out": self.check_out.isoformat() if self.check_out else None,
            "nights": self.nights,
            "party_size": self.party_size,
            "adults": self.adults,
            "children": self.children,
            "choice": self.choice.to_json() if self.choice else None,
            "needs": list(self.needs),
            "party_fit": self.party_fit,
            "free_capacity": self.free_capacity,
            "year_assumed": self.year_assumed,
            "one_night_assumed": self.one_night_assumed,
            "free_units": [u.name for u in self.free],
            "taken_units": list(self.taken),
            "unknown_units": list(self.unknown),
            "prices": {u.name: u.total for u in priced},
            "currency": priced[0].currency if priced else None,
            "price_from": any(u.price_from for u in priced),
            "catalog_url": self.catalog_url,
            "full_message": bool(self.full_message),
            "data_status": self.data_status,
            "data_age_seconds": self.data_age_seconds,
            "source": self.source,
        }


def _ranges_hit(ranges: Sequence[Sequence[str]], check_in: date, check_out: date) -> bool:
    """Whether any [start, end) range has a night from check_in up to check_out."""
    for item in ranges:
        try:
            start, end = date.fromisoformat(item[0]), date.fromisoformat(item[1])
        except (ValueError, IndexError, TypeError):
            continue
        if start < check_out and check_in < end:
            return True
    return False


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _known_until(snapshot: dict[str, Any]) -> date | None:
    """The first night the snapshot has no data for (WIZ-79), or None when it doesn't say."""
    return _parse_date(snapshot.get("known_until"))


def _capacity(unit: dict[str, Any]) -> int | None:
    """The most people a unit takes: MeruSync's MaxCapacity, else MaxAdult (WIZ-79)."""
    return _whole(unit.get("capacity"), 1, 1000) or _whole(unit.get("max_adults"), 1, 1000)


def party_fit(
    party: int | None,
    free: Sequence[dict[str, Any]],
    taken: Sequence[dict[str, Any]],
    unknown: Sequence[dict[str, Any]],
) -> tuple[str, int]:
    """(Availability.party_fit, the free units' known capacity together) for units from the
    snapshot (WIZ-79).

    The Full House is the same beds as the rooms it covers, so the capacity is the larger of
    the free rooms added up, and a free Full House plus the free rooms it doesn't cover.
    "unsure" rather than "too_big" when a free unit's capacity is missing, or a unit that
    couldn't be checked might be free too.
    """

    def whole(unit: dict[str, Any]) -> bool:
        return unit.get("scope") == "full_house"

    def covers(house: dict[str, Any], unit: dict[str, Any]) -> bool:
        keys = house.get("covers")
        return not whole(unit) and (keys is None or unit.get("key") in keys)

    rooms = [u for u in free if not whole(u)]
    totals = [sum(_capacity(u) or 0 for u in rooms)]
    for house in (u for u in free if whole(u)):
        rest = sum(_capacity(u) or 0 for u in rooms if not covers(house, u))
        totals.append((_capacity(house) or 0) + rest)
    most = max(totals)
    if not party or party <= most:
        return "", most
    # A Full House we couldn't check is certainly not free when one of its rooms is taken.
    maybe_free = [u for u in unknown if not (whole(u) and any(covers(u, t) for t in taken))]
    if maybe_free or any(_capacity(u) is None for u in free):
        return "unsure", most
    return "too_big", most


def check_stay(
    snapshot: dict[str, Any] | None,
    check_in: date,
    check_out: date,
    *,
    party_size: int | None = None,
    year_assumed: bool = False,
    one_night_assumed: bool = False,
    source: str = "chat",
    adults: int | None = None,
    children: int | None = None,
    chosen: Sequence[str] = (),
) -> Availability:
    """Which units are free from check_in to check_out (check-out morning excluded), and what
    each free one costs (see quote()).

    `snapshot` is services/api's GET /v1/availability JSON. Having no unit with fresh data
    makes the check "unconfirmed" (nothing free). A unit whose own data is stale is left out
    (listed in `unknown`), so one bad room doesn't stop answers about the others. A stay that
    ends after the snapshot's known_until is "too_far_ahead", never free (WIZ-79).
    """
    snapshot = snapshot or {}
    feeds = [f for f in snapshot.get("feeds") or [] if isinstance(f, dict)]
    data_status = str(snapshot.get("status") or "unavailable")
    base = Availability(
        status="unconfirmed",
        check_in=check_in,
        check_out=check_out,
        party_size=party_size,
        adults=adults,
        children=children,
        year_assumed=year_assumed,
        one_night_assumed=one_night_assumed,
        book_url=snapshot.get("book_url") or None,
        data_status=data_status,
        fetched_at=_parse_time(snapshot.get("fetched_at")),
        data_age_seconds=snapshot.get("age_seconds")
        if isinstance(snapshot.get("age_seconds"), int)
        else None,
        source=source,
    )

    def fresh(f: dict[str, Any]) -> bool:
        return not f.get("stale", True) and bool(f.get("fetched_at"))

    if data_status == "not_configured" or not feeds:
        return base
    known_until = _known_until(snapshot)
    if known_until is not None and check_out > known_until:
        return replace(base, status="too_far_ahead")
    checked = [u for u in feeds if fresh(u)]
    unknown = tuple(str(u.get("unit") or u.get("key") or "Room") for u in feeds if not fresh(u))
    if not checked:
        return replace(base, unknown=unknown)
    ages = [f.get("age_seconds") for f in checked]
    oldest = max((a for a in ages if isinstance(a, int)), default=base.data_age_seconds)
    free: list[FreeUnit] = []
    taken: list[str] = []
    taken_feeds: list[dict[str, Any]] = []
    free_feeds: dict[str, dict[str, Any]] = {}
    for unit in checked:
        name = str(unit.get("unit") or unit.get("key") or "Room")
        if _ranges_hit(unit.get("blocked") or [], check_in, check_out):
            taken.append(name)
            taken_feeds.append(unit)
            continue
        # WIZ-70: priced for the adults when known (children are not priced).
        total, price_from = quote(unit, check_in, check_out, adults or party_size)
        free.append(
            FreeUnit(
                name,
                unit.get("book_url") or base.book_url,
                total=total,
                currency=str(unit.get("currency") or "INR")[:8],
                price_from=price_from,
                adults_in_price=_whole(unit.get("adults_in_price"), 1, 100),
                max_adults=_whole(unit.get("max_adults"), 1, 100),
                capacity=_capacity(unit),
            )
        )
        free_feeds[name] = unit
    names = [str(u.get("unit") or u.get("key") or "Room") for u in feeds]
    choice = (
        _choose(chosen, names, free_feeds, check_in, check_out, adults, base.book_url)
        if chosen
        else None
    )
    fit, capacity = party_fit(
        party_size, list(free_feeds.values()), taken_feeds, [u for u in feeds if not fresh(u)]
    )
    return replace(
        base,
        party_fit=fit if free else "",
        free_capacity=capacity if free else None,
        status="free" if free else "none_free",
        free=tuple(free),
        choice=choice,
        taken=tuple(taken),
        unknown=unknown,
        whole_units=tuple(
            str(u.get("unit") or u.get("key") or "Room")
            for u in feeds
            if u.get("scope") == "full_house"
        ),
        data_age_seconds=oldest,
        data_status="ok" if not unknown else data_status,
    )


def _choose(
    chosen: Sequence[str],
    names: Sequence[str],
    free_feeds: dict[str, dict[str, Any]],
    check_in: date,
    check_out: date,
    adults: int | None,
    book_url: str | None,
) -> Choice | None:
    """The guest's chosen rooms, matched to our units, checked and priced (WIZ-53)."""
    by_key = {_key(n): n for n in names}
    picked: list[str] = []
    unmatched: list[str] = []
    for raw in chosen:
        name = by_key.get(_key(raw))
        if name is None:
            unmatched.append(raw)
        elif name not in picked:
            picked.append(name)
    if not picked:
        return None
    feeds = [free_feeds[n] for n in picked if n in free_feeds]
    currency = str((feeds[0].get("currency") if feeds else None) or "INR")[:8]
    base = Choice("quoted", unmatched=tuple(unmatched), currency=currency)
    not_free = tuple(n for n in picked if n not in free_feeds)
    if not_free:
        return replace(base, status="not_free", not_free=not_free)
    capacity: int | None = 0
    for unit in feeds:
        most = _number(unit.get("max_adults")) or _number(unit.get("adults_in_price"))
        capacity = capacity + int(most) if most and capacity is not None else None
    base = replace(base, capacity=capacity)
    if adults is None:
        return replace(base, status="adults_needed")
    split = split_adults(feeds, adults)
    if split is None:
        return replace(base, status="too_many_adults")
    rooms = []
    for name, unit, count in zip(picked, feeds, split, strict=True):
        total, price_from = quote(unit, check_in, check_out, count)
        included = int(_number(unit.get("adults_in_price")) or count)
        rooms.append(
            ChosenRoom(
                name,
                count,
                # WIZ-70: quoted rounded down to 50, so the discount and deposit use it too.
                None if price_from or total is None else round_down_50(total),
                unit.get("book_url") or book_url,
                extra_beds=max(count - included, 0),
                extra_bed_price=_number(unit.get("extra_adult_price")),
            )
        )
    if any(r.total is None for r in rooms):
        return replace(base, status="no_price", rooms=tuple(rooms))
    return replace(base, rooms=tuple(rooms))


def _age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 90:
        return "just now"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} minutes ago"
    return f"{round(minutes / 60)} hours ago"


def _day(value: date) -> str:
    return value.strftime("%a %-d %b %Y")


def _party(check: Availability) -> str:
    if check.adults:
        text = f"{check.adults} adult{'s' if check.adults != 1 else ''}"
        if check.children:
            text += f" and {check.children} child{'ren' if check.children != 1 else ''}"
        return text
    if check.party_size:
        return f"{check.party_size} people (how many are adults is not known)"
    return ""


def _size(unit: FreeUnit) -> str:
    if unit.max_adults and unit.adults_in_price and unit.max_adults > unit.adults_in_price:
        return (
            f" (up to {unit.max_adults} adults, with an extra bed for adults over "
            f"{unit.adults_in_price})"
        )
    if unit.max_adults:
        return f" (up to {unit.max_adults} adults)"
    return ""


# WIZ-69 (Naveen): the first discount offer, in his words, sent word for word.
# WIZ-70 (Naveen): no MeruSync Book Now link in any reply. A quote asks for the deposit
# instead; the team blocks the room once the screenshot arrives (services/api acknowledges it).
DEPOSIT_ASK = (
    "If you want to proceed, please transfer a {deposit} deposit and send us a screenshot, and "
    "the team will then block the room."
)
DISCOUNT_OFFER = "Yes, the lowest we can offer for {rooms} is {offer}.\n" + DEPOSIT_ASK


def discount_message(rooms: Sequence[str], total: float, currency: str) -> str:
    """The reply to the guest's first discount ask (WIZ-69): the discounted total
    (discounted_total) and the deposit (deposit_for), on two lines."""
    low = discounted_total(total)
    return DISCOUNT_OFFER.format(
        rooms=room_list(rooms) or "your stay",
        offer=money(low, currency),
        deposit=money(deposit_for(low), currency),
    )


def _discount_lines(
    total: float, currency: str, discount: str, rooms: Sequence[str] = ()
) -> list[str]:
    """WIZ-58/59: the discounted total, and how to take it (a deposit by transfer, as the
    Book Now link doesn't give that price). `discount` is "first", "again" or "given"."""
    low = discounted_total(total)
    offer, full = money(low, currency), money(total, currency)
    deposit = money(deposit_for(low), currency)
    if discount == "first":
        # WIZ-69: the whole reply is fixed; it replaces the price split and link above.
        return [
            "The guest asked for a discount. Ignore the instructions above about quoting the "
            "split, the booking link and the special-needs question. Reply with exactly this "
            "message, word for word, keeping its line break, and nothing else: "
            f'"{discount_message(rooms, total, currency)}" '
            "Only if the context chunks state our bank or UPI transfer details, add them on a "
            "new line after it (cite them as usual). Never go lower, never offer any other "
            "discount, and never give any booking link."
        ]
    if discount == "again":
        lines = [
            f"The guest is asking for a further discount after we already offered our lowest "
            f"total, {offer}. Do not lower the price again: say this is the lowest we can go, "
            "but you will check with the team and come back to them."
        ]
    else:
        lines = [
            f"We already offered the guest a discounted total of {offer} for the whole stay "
            f"(instead of {full}). Quote that total, not the full price."
        ]
    lines.append(
        "The Book Now link does not give the discounted price, so never give any booking "
        f"link. To book at {offer}, the guest transfers a deposit of {deposit} and sends us a "
        "screenshot of the transfer; the team then blocks the room. Give the bank or UPI "
        "transfer details only if the context chunks state them (cite them as usual); "
        "otherwise say the team will share them. Never promise the room is held before the "
        "team confirms."
    )
    return lines


# WIZ-65 (Naveen): short replies. Until the guest picks rooms, name the free rooms only; room
# details (floor, features, size) only when the guest asks about a room. Replaces the WIZ-60
# list of every room with its features.
ROOM_DETAILS_ON_ASK = (
    "Give details of a room (floor, view, features, size) only if the guest asks about it, "
    "from the context chunks."
)
# WIZ-68 (Naveen): the free-rooms reply is built in code, in his words, and sent word for word:
# the catalog link, then "Which room would you like?" naming whichever is shorter, the booked
# rooms or the free ones, or "Only Room X is available." when one room is free.
CATALOG_LOOK = "Have a look at our rooms here: {url}."
WHICH_ROOM = "Which room would you like?"
FREE_ROOMS_REPLY = (
    'Reply with exactly this message, word for word, and add nothing else about the rooms '
    'or availability: "{message}" If the guest also asked something else, answer that in one '
    "short sentence before it. " + ROOM_DETAILS_ON_ASK + " Do not recommend, suggest or "
    "single out any room."
)


def room_list(names: Sequence[str]) -> str:
    """ "Room 2", "Rooms 3 and 4", "Rooms 1, 2 and 5", or the names as they are joined with
    "and" when they aren't all "Room <n>" (WIZ-68)."""
    names = list(names)
    numbers = [m.group(1) for n in names if (m := re.fullmatch(r"Room\s+(\S+)", n.strip()))]
    if len(names) > 1 and len(numbers) == len(names):
        return "Rooms " + ", ".join(numbers[:-1]) + " and " + numbers[-1]
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " and " + names[-1]


def _free_rooms(check: Availability) -> tuple[list[str], bool]:
    """The free rooms' names, and whether they are all our rooms (every room was checked and
    is free). Whole-property units (the Full House) are never named."""
    whole = set(check.whole_units)
    free = [u.name for u in check.free if u.name not in whole]
    everything = not any(n not in whole for n in (*check.taken, *check.unknown))
    if not free:  # only a whole-property unit is free (not expected): name what is
        return [u.name for u in check.free], False
    return free, everything


def available_rooms_message(check: Availability) -> str:
    """The reply to "Which rooms are available?" (WIZ-80, Naveen): always the free rooms by
    name, or that they are all available, then the catalog link and the question."""
    free, everything = _free_rooms(check)
    if len(free) == 1:
        only = "Only " if check.taken else ""
        parts = [f"{only}{free[0]} is available."]
    elif everything:
        parts = ["All our rooms are available."]
    else:
        parts = [f"{room_list(free)} are available."]
    if check.catalog_url:
        parts.append(CATALOG_LOOK.format(url=check.catalog_url))
    if len(free) > 1:
        parts.append(WHICH_ROOM)
    return " ".join(parts)


def free_rooms_message(check: Availability) -> str:
    """The free-rooms reply (WIZ-68, Naveen), before the guest has chosen rooms. When they
    asked which rooms are available it is available_rooms_message() (WIZ-80)."""
    if check.list_rooms:
        return available_rooms_message(check)
    whole = set(check.whole_units)
    free = [u.name for u in check.free if u.name not in whole]
    taken = [n for n in check.taken if n not in whole]
    if not free:  # only a whole-property unit is free (not expected): name what is
        free = [u.name for u in check.free]
    parts = [CATALOG_LOOK.format(url=check.catalog_url)] if check.catalog_url else []
    if len(free) == 1 and taken:
        parts.append(f"Only {free[0]} is available.")
    elif not taken:
        parts.append(WHICH_ROOM)
    elif len(taken) <= len(free):
        verb = "is" if len(taken) == 1 else "are"
        parts.append(f"{WHICH_ROOM} {room_list(taken)} {verb} already booked.")
    else:
        verb = "is" if len(free) == 1 else "are"
        parts.append(f"{WHICH_ROOM} {room_list(free)} {verb} available.")
    return " ".join(parts)


# WIZ-79 (Naveen): fixed replies, sent word for word.
TOO_FAR_AHEAD = (
    "Since your booking date is well ahead in the future, I'll let someone from the team get "
    "back to you."
)
FIXED_REPLY = (
    'Reply with exactly this message, word for word, even if the guest asked about prices or a '
    'discount: "{message}" Say nothing else about rooms, availability, dates or prices, give no '
    "link and ask nothing. Only if the guest also asked about something else, answer that in "
    "one short sentence before it."
)


def _people(count: int | None) -> str:
    return f"{count} {'person' if count == 1 else 'people'}"


def _when(check: Availability) -> str:
    """ "on 20 Jan" for one night, "from 20 Jan to 23 Jan" for more."""
    if check.check_in is None or check.check_out is None:
        return "for these dates"
    start, end = check.check_in.strftime("%-d %b"), check.check_out.strftime("%-d %b")
    return f"on {start}" if check.nights == 1 else f"from {start} to {end}"


def party_too_big_message(check: Availability) -> str:
    """The reply when the party can't fit in all the free rooms together (WIZ-79)."""
    free, everything = _free_rooms(check)
    takes, party = _people(check.free_capacity), check.party_size
    if len(free) == 1:
        return (
            f"Only {free[0]} is available {_when(check)}. It takes up to {takes}, so it won't "
            f"accommodate your whole party of {party}."
        )
    if everything:
        return (
            f"Our rooms take up to {takes} in total, so we can't accommodate your whole party "
            f"of {party}."
        )
    return (
        f"Only {room_list(free)} are available {_when(check)}. Together they take up to {takes}, "
        f"so they won't accommodate your whole party of {party}."
    )


def party_unsure_message(check: Availability) -> str:
    """The reply when we can't tell whether the party fits: stale data for a room, or no
    capacity (WIZ-79)."""
    return (
        f"The team will confirm whether we can accommodate your whole party of "
        f"{check.party_size} {_when(check)} and get back to you."
    )


DIFFERENT_FLOORS = (
    "If the context chunks show these rooms are on different floors, tell the guest so "
    "(for example, Room 1 is on the ground floor and Room 5 on the first floor)."
)


# WIZ-67 (Naveen): exact wording, on its own line of the reply.
SPECIAL_NEEDS = "Is there anything special you need for your stay?"


def _choice_lines(
    check: Availability, choice: Choice, nights: int, discount: str = ""
) -> list[str]:
    lines: list[str] = []
    if choice.unmatched:
        lines.append(
            f"The guest also named {', '.join(choice.unmatched)}, which is not one of our rooms."
        )
    if choice.status == "not_free":
        lines.append(
            f"The guest chose {', '.join(choice.not_free)}, which is not free for these dates. "
            "Say so, offer the free rooms above, and ask which they would like. No prices yet."
        )
        return lines
    if choice.status == "adults_needed":
        lines.append(
            "The guest chose rooms but the number of adults is not known: ask how many adults "
            "and children are coming before giving any price."
        )
        return lines
    if choice.status == "too_many_adults":
        lines.append(
            f"The guest's chosen rooms take at most {choice.capacity} adults, but "
            f"{check.adults} are coming. Say so and suggest adding one of the other free rooms. "
            "No prices yet."
        )
        return lines
    if choice.status == "no_price":
        lines.append(
            "Some of the chosen rooms have no price for these dates: do not quote any price; "
            "say the team will confirm the price."
        )
        return lines
    plural = "s" if nights != 1 else ""
    lines.append(
        f"The guest chose: {', '.join(r.name for r in choice.rooms)}. Quote exactly this "
        f"split and total (direct booking price for the {nights} night{plural}):"
    )
    # WIZ-65 (Naveen): details are fine once the chosen room is confirmed free, but briefly.
    lines.append(
        "Keep this reply short: the price and the deposit step, plus at most one short line on "
        "what the chosen room offers (from the context chunks). Do not list the shared "
        "amenities or any other room."
    )
    for room in choice.rooms:
        line = f"- {room.name}: {room.adults} adult{'s' if room.adults != 1 else ''}, "
        line += f"{money(room.total or 0, choice.currency)}"
        if room.extra_beds and room.extra_bed_price:
            beds = f"{room.extra_beds} extra bed{'s' if room.extra_beds != 1 else ''}"
            line += (
                f" (includes {beds} at {money(room.extra_bed_price, choice.currency)} "
                "per bed per night)"
            )
        lines.append(line)
    if len(choice.rooms) > 1 and choice.total is not None:
        lines.append(f"Total: {money(choice.total, choice.currency)}")
    if any(r.extra_beds and r.extra_bed_price for r in choice.rooms):
        lines.append(
            "Tell the guest the extra bed costs the amount shown per night and is already "
            "added to that room's price."
        )
    if len(choice.rooms) > 1:
        lines.append(DIFFERENT_FLOORS)
    if discount and choice.total is not None:
        lines.extend(
            _discount_lines(
                choice.total, choice.currency, discount, [r.name for r in choice.rooms]
            )
        )
    if check.children:
        lines.append(
            "Children are not in these prices: use the context chunks for children's rules, "
            "and if they say nothing, say the team will confirm."
        )
    if not discount and choice.total is not None:
        # WIZ-70 (Naveen): no booking link; the deposit secures the room.
        lines.append(
            "Never give any booking link. After the price, add this on its own line, word for "
            f'word: "{DEPOSIT_ASK.format(deposit=money(deposit_for(choice.total), choice.currency))}" '
            "Give the bank or UPI transfer details only if the context chunks state them."
        )
    if not discount:
        # WIZ-67 (Naveen): once the room is decided, ask about special needs.
        lines.append(
            f'End the reply with this question on its own line, word for word: "{SPECIAL_NEEDS}" '
            "unless an earlier reply in this chat already asked it or the guest already told "
            "us what they need."
        )
    return lines


# WIZ-67 (Naveen): ask in a few words, like "Okay. How many people? Is it only 1 night?".
# Each need is the question to ask, word for word ({party} is the number of people).
# WIZ-74 (Naveen): "adults" only for a party of more than 2 whose adults aren't known, since
# a third adult in a room needs an extra bed.
NEED_WORDS = {
    "party": "How many people?",
    "adults": "Are all {party} adults, or is there a child?",
    "nights": "Is it only 1 night?",
}
# WIZ-74 (Naveen): never "Lovely"; open with one of these or similar.
OPENING_WORDS = '"Okay", "Thanks" or "Sure"'



def _needs_lines(check: Availability) -> list[str]:
    """WIZ-54: ask for the party size and the length of stay before saying what is free.
    WIZ-67: with these exact short questions."""
    asks = " ".join(
        NEED_WORDS[n].format(party=check.party_size or "") for n in check.needs if n in NEED_WORDS
    )
    return [
        "Before saying what is free, we need more from the guest. Reply only with a short "
        f"word such as {OPENING_WORDS} (never \"Lovely\") and then exactly this, word for word: "
        f'"{asks}" Do not reword or lengthen it, do not ask about adults and children '
        "separately, do not list rooms, do not say whether anything is free, and do not say "
        "you don't know."
    ]


# WIZ-73 (Naveen): when the one date asked is full, just say so.
FULLY_BOOKED = "Sorry, we're fully booked on {day}."


def fully_booked_message(check: Availability) -> str:
    """The reply for a single date with nothing free (WIZ-73), sent word for word. WIZ-78:
    the business's "Booking full message" from the knowledge follows on its own line."""
    day = check.check_in.strftime("%-d %b") if check.check_in else "that date"
    message = FULLY_BOOKED.format(day=day)
    return f"{message}\n{check.full_message}" if check.full_message else message


def needs_for(
    stay_party: int | None, one_night_assumed: bool, adults: int | None = None
) -> tuple[str, ...]:
    """What to ask before showing availability (WIZ-54, Naveen): the party size when it is
    unknown, and whether it is one night when only a check-in date was given. WIZ-74: for a
    party of more than 2 with the adults unknown, whether they are all adults."""
    needs = []
    if not stay_party:
        needs.append("party")
    elif stay_party > 2 and adults is None:
        needs.append("adults")
    if one_night_assumed:
        needs.append("nights")
    return tuple(needs)


# WIZ-70 (Naveen): "What's the cost?" before the guest picks a room: each free room's price
# for their party and nights, rounded down to 50, as a bullet list, and no Book Now link.
PRICE_LIST_INTRO = "Here are the prices for {nights} for {party}:"


def price_list_message(check: Availability) -> str:
    """The price list for the free rooms (WIZ-70), sent word for word. Whole-property units
    (the Full House) only when no single room is free."""
    whole = set(check.whole_units)
    units = [u for u in check.free if u.name not in whole] or list(check.free)
    nights = check.nights or 0
    people = (
        f"{check.adults} adult{'s' if check.adults != 1 else ''}"
        if check.adults
        else f"{check.party_size} people"
        if check.party_size
        else "your group"
    )
    if check.children:
        people += f" and {check.children} child{'ren' if check.children != 1 else ''}"
    lines = [
        PRICE_LIST_INTRO.format(nights=f"{nights} night{'s' if nights != 1 else ''}",
                                party=people)
    ]
    for unit in units:
        if unit.total is None:
            lines.append(f"- {unit.name}: the team will confirm the price")
            continue
        price = money(round_down_50(unit.total), unit.currency)
        lines.append(f"- {unit.name}: {'from ' if unit.price_from else ''}{price}")
    lines.append("Which room would you like?")
    return "\n".join(lines)


def availability_block(
    check: Availability | None, discount: str = "", price_asked: bool = False
) -> str:
    """The <availability> block for the answer prompt, or "" for no check. Unit names and
    links come from the admin's own config; nothing in it is guest text.

    WIZ-53: until the guest has chosen rooms the block lists the free rooms and their sizes
    with no prices; once they have, it gives each chosen room's adults and price and the
    total. WIZ-58: with a quoted total, `discount` "first" (the guest's first discount ask)
    adds the discounted total (discounted_total) to offer, and "again" (a further ask) says
    not to go lower but to check with the team. WIZ-59: any `discount` ("first", "again", or
    "given" when an earlier message asked) drops every Book Now link and gives the deposit
    (deposit_for) to transfer instead."""
    if check is None:
        return ""
    party = _party(check)
    if check.status == "too_far_ahead":
        # WIZ-79 (Naveen): before anything else; the team follows up, auto-replies stay on.
        lines = [
            "The guest's dates are too far ahead for our calendar.",
            FIXED_REPLY.format(message=TOO_FAR_AHEAD),
        ]
        return "<availability>\n" + "\n".join(lines) + "\n</availability>"
    if check.status == "dates_needed" or not (check.check_in and check.check_out):
        lines = [
            "The guest is asking about availability but their dates are not known yet.",
            "Reply only by asking for the details still needed, in a few words, such as "
            '"Okay. What date are you arriving, and for how many nights?"'
            + (
                " The party is known (below): never ask how many people again."
                if party
                else ' (and "How many people?" if not given).'
            )
            + " Do not say whether anything is free, and do not say you don't know.",
        ]
        if party:
            lines.append(f"Party: {party}")
        return "<availability>\n" + "\n".join(lines) + "\n</availability>"
    nights = check.nights or 0
    lines = [
        f"Dates asked: check-in {_day(check.check_in)}, check-out {_day(check.check_out)} "
        f"({nights} night{'s' if nights != 1 else ''})."
    ]
    if check.free and check.party_fit:
        # WIZ-79 (Naveen): instead of any question, room list, price or quote.
        too_big = check.party_fit == "too_big"
        message = party_too_big_message(check) if too_big else party_unsure_message(check)
        lines.append(FIXED_REPLY.format(message=message))
        return "<availability>\n" + "\n".join(lines) + "\n</availability>"
    full_on_the_day = check.status == "none_free" and check.one_night_assumed
    if check.one_night_assumed and "nights" not in check.needs and not full_on_the_day:
        lines.append(
            "The guest gave one date, so one night was assumed: say these results are for one "
            "night and offer to check a longer stay."
        )
    if party:
        lines.append(f"Party: {party}")
    # WIZ-73: the people / nights questions only when something is free on the date.
    if check.needs and check.status == "free":
        lines.extend(_needs_lines(check))
        return "<availability>\n" + "\n".join(lines) + "\n</availability>"
    if check.status == "unconfirmed":
        lines.append("Availability could not be checked: say the team will confirm shortly.")
    elif check.free:
        lines.append("Free for these dates (subject to confirmation on booking):")
        lines.extend(f"- {unit.name}{_size(unit)}" for unit in check.free)
        if check.choice is not None:
            lines.extend(_choice_lines(check, check.choice, nights, discount))
        else:
            if not price_asked:
                lines.append(
                    "The guest has not chosen rooms yet. Do not give any price: prices are "
                    "given once they choose."
                )
            if price_asked:
                # WIZ-70: the guest asked what it costs before choosing: the price list.
                lines.append(
                    "Reply with exactly this message, word for word, keeping its line breaks, "
                    f'and nothing else about prices or links: "{price_list_message(check)}" '
                    "Never give a booking link in this reply. Children are not in these "
                    "prices: if children are coming, add one short line that the team will "
                    "confirm any charge for them, unless the context chunks state it."
                    if check.children
                    else "Reply with exactly this message, word for word, keeping its line "
                    "breaks, and nothing else about prices or links: "
                    f'"{price_list_message(check)}" Never give a booking link in this reply.'
                )
            else:
                lines.append(FREE_ROOMS_REPLY.format(message=free_rooms_message(check)))
    elif full_on_the_day:
        # WIZ-73 (Naveen): a full date gets told so, with no people / nights question.
        lines.append(
            "Nothing is free on that date. Reply with exactly this, word for word, keeping its "
            f'line breaks, and nothing else: "{fully_booked_message(check)}" Do not ask how '
            "many people or how many nights, and never give any booking link."
        )
    elif check.full_message:
        # WIZ-78 (Naveen): the business's "Booking full message" instead of our own question.
        lines.append(
            "Nothing is free for these dates: say so in one short sentence, then add exactly "
            "this on a new line, word for word, keeping its line breaks: "
            f'"{check.full_message}" Ask nothing else. Never give any booking link.'
        )
    else:
        lines.append(
            "Nothing is free for these dates: say so in one short sentence and ask if they "
            "would like to try other dates. Never give any booking link."
        )
    if check.taken and check.free:
        lines.append(f"Not available: {', '.join(check.taken)}")
    if check.unknown and check.status != "unconfirmed":
        lines.append(
            f"Could not be checked right now: {', '.join(check.unknown)} (the team can confirm)."
        )
    lines.append(f"Calendar checked {_age(check.data_age_seconds)}.")
    return "<availability>\n" + "\n".join(lines) + "\n</availability>"


def _extract_llm(registry: ModelRegistry | None) -> ChatModel | None:
    if registry is None:
        return None
    for task in (EXTRACT_TASK, "summarise"):
        try:
            return registry.llm(task)
        except ModelConfigError:
            continue
    return None


def snapshot_units(snapshot: dict[str, Any] | None) -> list[str]:
    """Our unit (room) names in a services/api availability snapshot."""
    return [
        str(f.get("unit") or f.get("key"))
        for f in (snapshot or {}).get("feeds") or []
        if isinstance(f, dict) and (f.get("unit") or f.get("key"))
    ]


def read_stay(
    question: str,
    *,
    config: AvailabilityConfig,
    history: Sequence[Any] = (),
    customer: Any = None,
    guest: Any = None,
    snapshot: dict[str, Any] | None = None,
    registry: ModelRegistry | None = None,
    llm: ChatModel | None = None,
    today: date | None = None,
) -> StayRequest | None:
    """WIZ-75: the one extract call of a WhatsApp reply, made for every message (not only
    availability ones): the stay, party, chosen rooms, name and special requests, read with
    the stored guest details. None when no extract model is configured or the call fails.
    availability_for(stay=...) reuses it, so there is no second call."""
    model = llm or _extract_llm(registry)
    if model is None:
        log.warning("guest details: no extract model configured")
        return None
    return extract_stay(
        question,
        history,
        customer,
        llm=model,
        today=today or today_in(config.timezone),
        timeout=config.extract_timeout_seconds,
        max_nights=config.max_nights,
        units=snapshot_units(snapshot),
        guest=guest,
    )


# availability_for's `stay` when the caller hasn't read the message yet.
NOT_READ: Any = object()


def availability_for(
    question: str,
    *,
    snapshot: dict[str, Any] | None,
    config: AvailabilityConfig,
    history: Sequence[Any] = (),
    customer: Any = None,
    registry: ModelRegistry | None = None,
    llm: ChatModel | None = None,
    test_dates: tuple[date, date] | None = None,
    today: date | None = None,
    stay: Any = NOT_READ,
    guest: Any = None,
) -> Availability | None:
    """The availability check for this message, or None when there is none to make.

    None when the feature is off, there is no snapshot (the business has no MeruSync
    property), the message isn't about availability, or the dates couldn't be read. A check-in
    config.max_months_ahead or more from today is "too_far_ahead" before anything else is
    looked at (WIZ-79). `test_dates` (the Ask page's preview) skips the gate and the model. `stay` (WIZ-75) is the caller's read_stay()
    result (None: the read failed), used instead of calling the model again; `guest` is the
    stored guest details, which fill a party the read missed.
    """
    if not config.enabled or not snapshot or snapshot.get("status") == "not_configured":
        return None
    today = today or today_in(config.timezone)
    far = add_months(today, config.max_months_ahead)
    if test_dates is not None:
        check_in, check_out = test_dates
        if check_in >= far:
            return Availability("too_far_ahead", check_in, check_out, source="test")
        return check_stay(snapshot, check_in, check_out, source="test")
    if not looks_like_availability(question, history):
        return None
    if stay is NOT_READ:
        model = llm or _extract_llm(registry)
        if model is None:
            log.warning("availability: no extract model configured")
            return None
        stay = extract_stay(
            question,
            history,
            customer,
            llm=model,
            today=today,
            timeout=config.extract_timeout_seconds,
            max_nights=config.max_nights,
            units=snapshot_units(snapshot),
            guest=guest,
        )
    if stay is None or not stay.about_availability:
        return None
    stay = remembered_party(stay, customer, guest)
    if stay.asked_check_in is not None and stay.asked_check_in >= far:
        return Availability(
            status="too_far_ahead",
            check_in=stay.asked_check_in,
            check_out=stay.check_out,
            party_size=stay.party_size,
            adults=stay.adults,
            children=stay.children,
            year_assumed=stay.year_assumed,
            one_night_assumed=stay.one_night_assumed,
        )
    if stay.check_in is None or stay.check_out is None:
        if stay.detail:
            log.info("availability dates dropped: %s", stay.detail)
        return Availability(
            status="dates_needed",
            party_size=stay.party_size,
            adults=stay.adults,
            children=stay.children,
        )
    check = check_stay(
        snapshot,
        stay.check_in,
        stay.check_out,
        party_size=stay.party_size,
        year_assumed=stay.year_assumed,
        one_night_assumed=stay.one_night_assumed,
        adults=stay.adults,
        children=stay.children,
        chosen=stay.rooms,
    )
    if check.status != "free":
        # WIZ-73: the date is checked first; a full (or unchecked) date asks nothing more.
        return check
    if check.party_fit:
        # WIZ-79: the party can't (or may not) fit: nothing more to ask, and no quote to keep.
        return replace(check, choice=None)
    return replace(
        check, needs=needs_for(stay.party_size, stay.one_night_assumed, stay.adults)
    )


def remembered_party(stay: StayRequest, customer: Any, guest: Any = None) -> StayRequest:
    """WIZ-74 (Naveen): the party, once said, is never asked again.

    When the extract found no party (the message saying it is older than the turns it reads),
    the stored guest details' party (WIZ-75) is used, else the customer summary's. A party of 1 or 2 with no split is taken as all
    adults (no extra bed is possible); a bigger one keeps adults unknown, so needs_for() asks.
    """
    party, adults, children = stay.party_size, stay.adults, stay.children
    summary = CustomerSummary.coerce(customer)
    details = GuestDetails.coerce(guest)
    remembered = None
    if details is not None and details.people() is not None:
        remembered = (details.people(), details.adults, details.children)
    elif summary is not None:
        remembered = summary.party_count()
    if remembered is not None:
        known, known_adults, known_children = remembered
        if party is None:
            party, adults, children = known, known_adults, known_children
        elif adults is None and known_adults is not None and known == party:
            adults, children = known_adults, known_children
    if party is not None and adults is None and children is not None and children < party:
        adults = party - children
    if party is not None and adults is None and party <= 2:
        adults, children = party, 0
    if adults is not None:
        party = adults + (children or 0)
    return replace(stay, party_size=party, adults=adults, children=children)
