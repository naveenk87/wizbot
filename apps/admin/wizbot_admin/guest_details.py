"""The guest's details, stored against the chat, and their system prompt section (WIZ-75).

Purpose:
    Naveen (2026-12-16): the details the bot acts on (name, check-in date, nights, check-out
    date, adults, children, selected rooms, special requests...) are structured fields stored
    in services/api's guest_details table, one row per contact, not inside the LLM-written
    customer summary. Every WhatsApp reply reads them from the guest's messages before
    answering, so a change shows on the reply to that very message, and the system prompt
    gets them as a fixed section, every field listed and "not given yet" until known.

    On the reply path (routers/internal.py) services/api sends the stored details
    (GuestDetails.from_api). One extract call (wizbot_admin.availability.read_stay, model task
    "extract") reads the latest message with the recent history and the stored details, and
    returns the stay, party, chosen rooms, name and special requests; read_from_stay() turns
    that into a GuestRead (None = not read this time). merge_read() applies it (latest wins,
    admin-edited fields never change, the same rules as services/api's
    app.services.guest_details.merge_read), the merged details go into the prompt
    (guest_details_section) and the availability check, and the GuestRead goes back in the
    /internal/replies response for services/api to store.

    The customer summary (WIZ-38/44) keeps the soft extras (looking for, travelling from,
    other facts, language, party notes); the <customer> block leaves out what this section
    gives a value for (GuestDetails.summary_fields_shown). Values are the guest's words, defused with clean(); the
    section is data in the system message, never instructions.

How it is used:
    routers/internal.py (WhatsApp replies), answering.answer_question(guest_details=...),
    llm_retry.py (a resend keeps the original section), routers/chats.py (the Chats panel's
    Guest details section and Edit form).

Contents:
    NOT_GIVEN, GUEST_FIELDS, LABELS, SUMMARY_FIELDS_SHOWN: the vocabulary.
    GuestDetails: the stored details and when they last changed (from_api, coerce, is_blank,
        people,
        summary_fields_shown, ask_view).
    GuestRead: what one reply read (to_json).
    day(value): a date written out ("Sat 26 Dec 2026").
    read_from_stay(stay, units): a GuestRead from the extract's StayRequest.
    merge_read(details, read): the stored details with a reply's read merged in.
    guest_lines(details), guest_details_section(details): the prompt section.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from .prompting import clean

if TYPE_CHECKING:
    from .availability import StayRequest

NOT_GIVEN = "not given yet"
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
# The section's lines (and the Chats panel's labels), in order.
LABELS = {
    "name": "Name",
    "check_in": "Check-in date",
    "nights": "Nights",
    "check_out": "Check-out date",
    "adults": "Adults",
    "children": "Children",
    "party_size": "People",
    "selected_rooms": "Selected rooms",
    "special_requests": "Special requests",
}
LIST_FIELDS = ("selected_rooms", "special_requests")
# Customer summary fields this section can give (summary field -> guest fields), left out of
# the <customer> block once the section has a value for them (the party's notes still go
# there, as "party notes").
SUMMARY_FIELDS_SHOWN = {
    "name": ("name",),
    "stay": ("check_in", "check_out", "nights"),
    "party": ("adults", "children", "party_size"),
    "special_requests": ("special_requests",),
}


def _cut(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())[:MAX_TEXT] or None
    return value


def _cut_list(value: Any) -> Any:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        items = [_cut(str(v)) for v in value if v is not None and str(v).strip()]
        return [v for v in items if v][:MAX_ITEMS]
    return value


class GuestDetails(BaseModel):
    """The stored details (services/api's GuestDetailsData) and the admin-edited fields."""

    model_config = ConfigDict(extra="ignore", from_attributes=True)

    name: str | None = None
    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None
    adults: int | None = None
    children: int | None = None
    party_size: int | None = None
    selected_rooms: list[str] = []
    special_requests: list[str] = []
    admin_edited_fields: list[str] = []
    # When services/api last changed them (WIZ-76: the Chats panel shows it); not a field.
    updated_at: datetime | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _cut_name(cls, value: Any) -> Any:
        return _cut(value)

    @field_validator("selected_rooms", "special_requests", mode="before")
    @classmethod
    def _cut_lists(cls, value: Any) -> Any:
        return _cut_list(value)

    @field_validator("updated_at", mode="before")
    @classmethod
    def _lenient_time(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        return value if isinstance(value, datetime) else None

    @field_validator("admin_edited_fields", mode="before")
    @classmethod
    def _known_fields(cls, value: Any) -> Any:
        return [f for f in (value or []) if f in GUEST_FIELDS]

    @classmethod
    def from_api(cls, body: Mapping[str, Any] | None) -> GuestDetails:
        """From services/api's {data, admin_edited_fields, updated_at} (None or junk: empty
        details)."""
        if not body:
            return cls()
        try:
            return cls.model_validate(
                {
                    **(body.get("data") or {}),
                    "admin_edited_fields": body.get("admin_edited_fields"),
                    "updated_at": body.get("updated_at"),
                }
            )
        except (ValidationError, AttributeError, TypeError):
            return cls()

    @classmethod
    def coerce(cls, value: Any) -> GuestDetails | None:
        """A GuestDetails from a GuestDetails, a dict of fields, or None."""
        if value is None or isinstance(value, GuestDetails):
            return value
        try:
            return cls.model_validate(value)
        except ValidationError:
            return None

    def data(self) -> dict[str, Any]:
        """The fields only, as JSON-ready values (the API's PATCH shape)."""
        return self.model_dump(mode="json", include=set(GUEST_FIELDS))

    def is_blank(self) -> bool:
        """Whether no field has a value."""
        return all(getattr(self, f) in (None, []) for f in GUEST_FIELDS)

    def people(self) -> int | None:
        """How many are coming: adults + children when adults are known, else the total."""
        if self.adults is not None:
            return self.adults + (self.children or 0) or None
        return self.party_size

    def summary_fields_shown(self) -> tuple[str, ...]:
        """The summary fields the section already gives a value for, so the <customer>
        block leaves them out (a summary value the section lacks, such as a name said before
        the guest details existed, still reaches the model)."""
        return tuple(
            summary_field
            for summary_field, fields in SUMMARY_FIELDS_SHOWN.items()
            if any(getattr(self, f) not in (None, []) for f in fields)
        )

    def ask_view(self, summary: Any) -> dict[str, Any] | None:
        """The enquirer's <still_to_ask> view (stages.missing_details): the summary's fields,
        with the stay and party from these details when they have them (WIZ-75). None, like
        no summary, when nothing at all is known yet."""
        if summary is None and self.is_blank():
            return None
        base = summary.data() if hasattr(summary, "data") else dict(summary or {})
        view = dict(base)
        if self.check_in:
            view["stay"] = self.check_in.isoformat()
        if self.people() is not None:
            view["party"] = self.people()
        return view


@dataclass(frozen=True)
class GuestRead:
    """What one reply read from the guest's messages; None means not read this time."""

    name: str | None = None
    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None
    adults: int | None = None
    children: int | None = None
    party_size: int | None = None
    selected_rooms: tuple[str, ...] | None = None
    special_requests: tuple[str, ...] | None = None

    def is_empty(self) -> bool:
        """Whether nothing was read."""
        return all(getattr(self, f) is None for f in GUEST_FIELDS)

    def to_json(self) -> dict[str, Any]:
        """For services/api (GuestDetailsRead)."""
        out: dict[str, Any] = {}
        for name in GUEST_FIELDS:
            value = getattr(self, name)
            if isinstance(value, date):
                value = value.isoformat()
            elif isinstance(value, tuple):
                value = list(value)
            out[name] = value
        return out


def day(value: date) -> str:
    """A date as the section writes it, e.g. "Sat 26 Dec 2026"."""
    return f"{value:%a} {value.day} {value:%b %Y}"


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _rooms(raw: Sequence[str], units: Sequence[str]) -> tuple[str, ...] | None:
    """The rooms the guest chose, by our names (unknown names dropped); with no unit list,
    the names as the model gave them. None when none were chosen (not read)."""
    if not raw:
        return None
    if not units:
        picked = [_cut(str(r)) for r in raw]
    else:
        by_key = {_key(u): u for u in units}
        picked = [by_key[_key(r)] for r in raw if _key(r) in by_key]
    out = tuple(dict.fromkeys(p for p in picked if p))[:MAX_ITEMS]
    return out or None


def read_from_stay(stay: StayRequest | None, units: Sequence[str] = ()) -> GuestRead:
    """The GuestRead for one extract result (empty when there is none).

    One date only (one_night_assumed, WIZ-54: the guest hasn't said it is one night) reads
    the check-in alone. Chosen rooms are matched to our unit names.
    """
    if stay is None:
        return GuestRead()
    one_date = stay.one_night_assumed
    requests = stay.special_requests
    return GuestRead(
        name=_cut(stay.name) if stay.name else None,
        check_in=stay.check_in,
        check_out=None if one_date else stay.check_out,
        nights=None if one_date else stay.nights,
        adults=stay.adults,
        children=stay.children,
        party_size=stay.party_size,
        selected_rooms=_rooms(stay.rooms, units),
        special_requests=None if requests is None else tuple(_cut_list(list(requests))),
    )


def merge_read(details: GuestDetails | None, read: GuestRead | None) -> GuestDetails:
    """`details` with a reply's read merged in (services/api's merge_read, same rules).

    Name, counts and lists: a value read replaces the stored one. Dates: check-in with
    check-out or nights replaces the stay; check-in alone replaces it, and clears check-out
    and nights when it moved; nights alone moves check-out from the stored check-in. Adults
    known -> party_size is adults + children; a new total the stored split doesn't add up to
    clears the split. Admin-edited fields never change.
    """
    base = details or GuestDetails()
    if read is None or read.is_empty():
        return base
    locked = base.admin_edited_fields
    out = base.data()
    out.update(check_in=base.check_in, check_out=base.check_out)

    def put(name: str, value: Any) -> None:
        if name not in locked:
            out[name] = value

    if read.name is not None:
        put("name", read.name)
    for name in LIST_FIELDS:
        value = getattr(read, name)
        if value is not None:
            put(name, list(value))
    check_in, check_out = read.check_in, read.check_out
    if check_in is None and read.nights and out.get("check_in"):
        check_in = out["check_in"]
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
        put("adults", None)
        put("children", None)
    if out.get("adults") is not None and (read.adults is not None or read.children is not None):
        put("party_size", (out["adults"] + (out.get("children") or 0)) or None)
    return GuestDetails.model_validate({**out, "admin_edited_fields": locked})


def _text(value: Any) -> str | None:
    if value is None or value == []:
        return None
    if isinstance(value, date):
        return day(value)
    if isinstance(value, list):
        return ", ".join(value) if value else None
    return str(value)


def guest_lines(details: GuestDetails | None) -> list[tuple[str, str]]:
    """(label, value) for every section line, NOT_GIVEN where nothing is known."""
    d = details or GuestDetails()
    values = {name: _text(getattr(d, name)) for name in LABELS}
    values["special_requests"] = "; ".join(d.special_requests) or None
    return [
        (label, clean(values[name]) if values[name] else NOT_GIVEN)
        for name, label in LABELS.items()
    ]


def guest_details_section(details: GuestDetails | None) -> str:
    """The Guest details section for the system message, ending in a blank line."""
    from .answering import load_prompt  # answering imports this module

    fields = "\n".join(f"{label}: {value}" for label, value in guest_lines(details))
    return load_prompt()["guest_details_section"].replace("{fields}", fields).strip() + "\n\n"
