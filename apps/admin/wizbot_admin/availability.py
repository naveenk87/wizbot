"""Room availability and prices in replies: dates from the chat, the free-room check and the
prompt block (WIZ-47, WIZ-49).

Purpose:
    services/api caches each room's taken nights and nightly rates from MeruSync's Book Now
    endpoint (app.services.availability there) and sends them with each reply (`availability` in POST /internal/replies);
    the Ask page fetches the same snapshot from GET /v1/availability. This module turns that
    into what the answer prompt needs, as a fixed step rather than a model tool call:

    1. Gate: looks_like_availability() is a cheap word check (available, free, book, nights,
       check-in, dates...), so ordinary questions never pay for step 2.
    2. Dates: extract_stay() asks the "extract" model (one small call, logged in the LLM call
       log with source "availability") for check-in, check-out or nights, party size and
       whether the guest said the year, as JSON, from the message, the last few turns and the
       customer summary's stay. resolve_stay() then checks it: no past dates, check-out after
       check-in, at most AVAILABILITY_MAX_NIGHTS, at most 400 days ahead.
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
    4. Block: availability_block() renders the <availability> block for the answer prompt:
       the dates, the free units with their Book Now links, the taken ones, and how old the
       data is, each free unit's total in INR; or a note to ask for the dates.
       answer_prompt.yaml's rule 9 says to use only this block for availability and prices,
       never to promise or hold a room, to say "subject to confirmation on booking", to quote
       a total only as the direct-booking price on the Book Now link ("from" when the block
       says so) and never to invent or discount a price.

    No guest data goes to MeruSync: services/api reads it with no guest details. The check
    that is kept (Availability.to_json, stored by services/api for the Chats panel and in
    knowledge_questions.availability) holds dates, unit names and numbers only.

How it is used:
    routers/internal.py and routers/ask.py call availability_for(...) and pass the result to
    answering.answer_question(availability=...). routers/availability.py shows the units.

Contents:
    STATUSES: free, none_free, unconfirmed, dates_needed.
    AvailabilityConfig: AVAILABILITY_ENABLED, _TIMEZONE, _EXTRACT_TIMEOUT_SECONDS, _MAX_NIGHTS.
    looks_like_availability(question, history): the gate.
    StayRequest, load_prompt(), build_extract_messages(...), extract_stay(...),
        resolve_stay(data, today, max_nights): reading the dates.
    FreeUnit, quote(unit, check_in, check_out, party_size): a free unit and its price.
    Availability, check_stay(snapshot, check_in, check_out, ...): the check.
    money(amount, currency): "5,192 INR".
    availability_block(check): the prompt block.
    availability_for(...): steps 1 to 3 together.
    today_in(timezone): today's date at the property.
    DateError, parse_dates(check_in, check_out, max_nights): dates typed by an admin.
"""

from __future__ import annotations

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
from .prompting import THINK, clean, invoke_with_timeout

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .ai.registry import ModelRegistry
    from .config import Settings

log = logging.getLogger("wizbot_admin.availability")

PROMPT_FILE = Path(__file__).parent / "ai" / "availability_prompt.yaml"
STATUSES = ("free", "none_free", "unconfirmed", "dates_needed")
EXTRACT_TASK = "extract"
HISTORY_TURNS = 6
HORIZON_DAYS = 400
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

    @classmethod
    def from_settings(cls, settings: Settings) -> AvailabilityConfig:
        """From Settings (AVAILABILITY_ENABLED and friends)."""
        return cls(
            enabled=settings.availability_enabled,
            timezone=settings.availability_timezone,
            extract_timeout_seconds=max(1.0, settings.availability_extract_timeout_seconds),
            max_nights=max(1, settings.availability_max_nights),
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


def looks_like_availability(question: str, history: Sequence[Any] = ()) -> bool:
    """Whether the message may be about availability: an availability word in it, or a date
    in it while one of the last few customer turns had an availability word."""
    if _INTENT.search(question):
        return True
    if not _DATEISH.search(question):
        return False
    recent = [t for t in history if getattr(t, "role", "") == "customer"][-3:]
    return any(_INTENT.search(str(t.text or "")) for t in recent)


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
    detail: str = ""  # why dates were thrown away, for the log only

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


def _stay_line(customer: Any) -> str:
    summary = CustomerSummary.coerce(customer)
    stay = summary.stay if summary is not None else None
    if stay is None:
        return ""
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
    question: str, history: Sequence[Any], customer: Any, today: date
) -> list[tuple[str, str]]:
    """The extract prompt: rules, then today's date, the summary's stay, the last
    HISTORY_TURNS turns and the message (guest text defused with prompting.clean)."""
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
        .replace("{stay}", _stay_line(customer))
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


def resolve_stay(data: dict[str, Any], today: date, max_nights: int = 30) -> StayRequest:
    """The model's JSON as a checked StayRequest.

    Check-out comes from check_out, else check_in + nights, else (WIZ-51: one date, as in
    "availability on 15th Dec") check_in + 1 night, flagged one_night_assumed. Dates are dropped (so the guest is
    asked) when check-in is in the past or more than HORIZON_DAYS ahead, check-out isn't after
    check-in, or the stay is longer than `max_nights`.
    """
    about = bool(data.get("about_availability"))
    party = _whole(data.get("party_size"), 1, 100)
    check_in = _parse_date(data.get("check_in"))
    check_out = _parse_date(data.get("check_out"))
    nights = _whole(data.get("nights"), 1, 366)
    one_night = False
    if check_in and not check_out and nights:
        check_out = check_in + timedelta(days=nights)
    elif check_in and not check_out:
        check_out, one_night = check_in + timedelta(days=1), True
    year_assumed = not bool(data.get("year_stated", True))
    base = StayRequest(about, party_size=party)
    if check_in is None or check_out is None:
        return base
    if check_in < today:
        return replace(base, detail="check-in in the past")
    if check_in > today + timedelta(days=HORIZON_DAYS):
        return replace(base, detail="check-in too far ahead")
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
) -> StayRequest | None:
    """Ask the extract model for the stay; None when the model fails or its reply isn't JSON
    (the reply then goes ahead without availability)."""
    messages = build_extract_messages(question, history, customer, today)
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
    taken: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()  # units whose own data is stale or missing: not checked
    book_url: str | None = None  # the property's own Book Now link, when there is one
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
            "year_assumed": self.year_assumed,
            "one_night_assumed": self.one_night_assumed,
            "free_units": [u.name for u in self.free],
            "taken_units": list(self.taken),
            "unknown_units": list(self.unknown),
            "prices": {u.name: u.total for u in priced},
            "currency": priced[0].currency if priced else None,
            "price_from": any(u.price_from for u in priced),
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


def check_stay(
    snapshot: dict[str, Any] | None,
    check_in: date,
    check_out: date,
    *,
    party_size: int | None = None,
    year_assumed: bool = False,
    one_night_assumed: bool = False,
    source: str = "chat",
) -> Availability:
    """Which units are free from check_in to check_out (check-out morning excluded), and what
    each free one costs (see quote()).

    `snapshot` is services/api's GET /v1/availability JSON. Having no unit with fresh data
    makes the check "unconfirmed" (nothing free). A unit whose own data is stale is left out
    (listed in `unknown`), so one bad room doesn't stop answers about the others.
    """
    snapshot = snapshot or {}
    feeds = [f for f in snapshot.get("feeds") or [] if isinstance(f, dict)]
    data_status = str(snapshot.get("status") or "unavailable")
    base = Availability(
        status="unconfirmed",
        check_in=check_in,
        check_out=check_out,
        party_size=party_size,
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
    checked = [u for u in feeds if fresh(u)]
    unknown = tuple(str(u.get("unit") or u.get("key") or "Room") for u in feeds if not fresh(u))
    if not checked:
        return replace(base, unknown=unknown)
    ages = [f.get("age_seconds") for f in checked]
    oldest = max((a for a in ages if isinstance(a, int)), default=base.data_age_seconds)
    free: list[FreeUnit] = []
    taken: list[str] = []
    for unit in checked:
        name = str(unit.get("unit") or unit.get("key") or "Room")
        if _ranges_hit(unit.get("blocked") or [], check_in, check_out):
            taken.append(name)
            continue
        total, price_from = quote(unit, check_in, check_out, party_size)
        free.append(
            FreeUnit(
                name,
                unit.get("book_url") or base.book_url,
                total=total,
                currency=str(unit.get("currency") or "INR")[:8],
                price_from=price_from,
            )
        )
    return replace(
        base,
        status="free" if free else "none_free",
        free=tuple(free),
        taken=tuple(taken),
        unknown=unknown,
        data_age_seconds=oldest,
        data_status="ok" if not unknown else data_status,
    )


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


def availability_block(check: Availability | None) -> str:
    """The <availability> block for the answer prompt, or "" for no check. Unit names and
    links come from the admin's own config; nothing in it is guest text."""
    if check is None:
        return ""
    if check.status == "dates_needed" or not (check.check_in and check.check_out):
        lines = [
            "The guest is asking about availability but their dates are not known yet.",
            "Reply only by asking for the details still needed: their check-in date and how "
            "many nights (and how many people, if not given). Do not say whether anything is "
            "free, and do not say you don't know.",
        ]
        if check.party_size:
            lines.append(f"Party size: {check.party_size}")
        return "<availability>\n" + "\n".join(lines) + "\n</availability>"
    nights = check.nights or 0
    lines = [
        f"Dates asked: check-in {_day(check.check_in)}, check-out {_day(check.check_out)} "
        f"({nights} night{'s' if nights != 1 else ''})."
    ]
    if check.one_night_assumed:
        lines.append(
            "The guest gave one date, so one night was assumed: say these results are for one "
            "night and offer to check a longer stay."
        )
    if check.year_assumed:
        lines.append(
            f"The guest did not say the year; {check.check_in.year} was assumed. Say which "
            "year you mean."
        )
    if check.party_size:
        lines.append(f"Party size: {check.party_size}")
    elif check.status == "free":
        lines.append(
            "Party size not known: give the free rooms with their \"from\" prices, then ask "
            "how many adults are coming so the exact price can be given."
        )
    if check.status == "unconfirmed":
        lines.append("Availability could not be checked: say the team will confirm shortly.")
    elif check.free:
        lines.append("Free for these dates (subject to confirmation on booking):")
        for unit in check.free:
            line = f"- {unit.name}"
            if unit.total is not None:
                words = "from " if unit.price_from else ""
                party = (
                    f" for {check.party_size} adults"
                    if check.party_size and not unit.price_from
                    else ""
                )
                line += (
                    f": {words}{money(unit.total, unit.currency)} in total for the "
                    f"{nights} night{'s' if nights != 1 else ''}{party} (direct booking price)"
                )
            else:
                line += ": no price available, do not quote one"
            if unit.book_url:
                line += f", book at {unit.book_url}"
            lines.append(line)
    else:
        lines.append("Nothing is free for these dates.")
        if check.book_url:
            lines.append(f"Other dates can be checked at {check.book_url}")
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
) -> Availability | None:
    """The availability check for this message, or None when there is none to make.

    None when the feature is off, there is no snapshot (the business has no MeruSync
    property), the message isn't about availability, or the dates couldn't be read. `test_dates` (the Ask
    page's preview) skips the gate and the model.
    """
    if not config.enabled or not snapshot or snapshot.get("status") == "not_configured":
        return None
    today = today or today_in(config.timezone)
    if test_dates is not None:
        check_in, check_out = test_dates
        return check_stay(snapshot, check_in, check_out, source="test")
    if not looks_like_availability(question, history):
        return None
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
    )
    if stay is None or not stay.about_availability:
        return None
    if stay.check_in is None or stay.check_out is None:
        if stay.detail:
            log.info("availability dates dropped: %s", stay.detail)
        return Availability(status="dates_needed", party_size=stay.party_size)
    return check_stay(
        snapshot,
        stay.check_in,
        stay.check_out,
        party_size=stay.party_size,
        year_assumed=stay.year_assumed,
        one_night_assumed=stay.one_night_assumed,
    )
