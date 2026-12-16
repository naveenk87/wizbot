"""The Guest details section of the WhatsApp reply prompt (WIZ-75).

Purpose:
    Naveen (2026-12-16): the system prompt has a fixed section of the guest's details (name,
    check-in date, nights, check-out date, adults, children, selected rooms, special
    requests...), each "not given yet" until the guest says it, updated whenever the guest
    changes it, and sent with every reply once given.

    The details live in the customer summary (WIZ-38), so there is one store. The summariser
    fills name, special requests and the rest in the background after a reply; that is too
    late for a change the guest makes in the message being answered. So on the reply path the
    availability check (wizbot_admin.availability, which reads dates, party and the rooms the
    guest chose) is turned into GuestDetails (from_availability) and merged into the summary
    before the prompt is built (apply_guest_details): latest wins, a value not read this time
    keeps the stored one, and fields an admin corrected are never touched. The same
    GuestDetails go back to services/api in the /internal/replies response, and its
    SummaryStore.record_guest_details merges them the same way into the stored summary, so the
    next reply (and the Chats panel) has them even after they scroll out of the history.

    guest_details_section() renders the section from answer_prompt.yaml's
    guest_details_section, every field on its own line, guest text defused with clean(). It is
    data in the system message, never instructions: the rules say so.

How it is used:
    routers/internal.py (the WhatsApp reply) calls from_availability and apply_guest_details
    and passes guest_details=True to answering.answer_question, which renders the section
    into {guest_details} and leaves those fields out of the <customer> block.
    llm_retry.py copies an original call's section into a resend.

Contents:
    NOT_GIVEN, GUEST_FIELDS, SUMMARY_FIELDS_SHOWN: the vocabulary.
    GuestDetails: what one reply read (to_json for services/api).
    day(value): a date written out ("Sat 26 Dec 2026").
    from_availability(check): GuestDetails from an availability check, or None.
    apply_guest_details(summary, details): the summary with the details merged in.
    guest_lines(summary), guest_details_section(summary): the prompt section.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from .customer_summary import CustomerSummary
from .prompting import clean

if TYPE_CHECKING:
    from .availability import Availability

NOT_GIVEN = "not given yet"
# The section's lines, in order (label as the model reads it).
GUEST_FIELDS = (
    "Name",
    "Check-in date",
    "Nights",
    "Check-out date",
    "Adults",
    "Children",
    "Party notes",
    "Selected rooms",
    "Special requests",
)
# Summary fields the section gives, so the <customer> block leaves them out (the party's
# notes are a section line too).
SUMMARY_FIELDS_SHOWN = ("name", "stay", "party", "selected_rooms", "special_requests")


@dataclass(frozen=True)
class GuestDetails:
    """The details one reply read from the guest; None (or no rooms) means not read."""

    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None
    adults: int | None = None
    children: int | None = None
    selected_rooms: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        """Whether nothing was read."""
        return (
            self.check_in is None
            and self.adults is None
            and self.children is None
            and not self.selected_rooms
        )

    def to_json(self) -> dict[str, Any]:
        """For services/api's SummaryStore.record_guest_details: names and numbers only."""
        return {
            "check_in": self.check_in.isoformat() if self.check_in else None,
            "check_out": self.check_out.isoformat() if self.check_out else None,
            "nights": self.nights,
            "adults": self.adults,
            "children": self.children,
            "selected_rooms": list(self.selected_rooms),
        }


def day(value: date) -> str:
    """A date as the section writes it, e.g. "Sat 26 Dec 2026" (services/api: the same)."""
    return f"{value:%a} {value.day} {value:%b %Y}"


def from_availability(check: Availability | None) -> GuestDetails | None:
    """The guest details an availability check read, or None when it read none.

    Only a chat check counts (not the Ask page's typed test dates). A check-in with no length
    yet (one_night_assumed: the guest gave one date and hasn't said it is one night, WIZ-54)
    keeps the check-in only. Selected rooms are the rooms the guest picked, by our names.
    """
    if check is None or check.source != "chat":
        return None
    check_out = None if check.one_night_assumed else check.check_out
    details = GuestDetails(
        check_in=check.check_in,
        check_out=check_out if check.check_in else None,
        nights=check.nights if check_out and check.check_in else None,
        adults=check.adults,
        children=check.children,
        selected_rooms=tuple(check.choice.picked) if check.choice else (),
    )
    return None if details.is_empty() else details


def _merge_data(
    data: dict[str, Any], details: GuestDetails, locked: Sequence[str]
) -> dict[str, Any]:
    """services/api's merge_guest_details, on summary data (see apply_guest_details)."""
    out = dict(data)
    if "stay" not in locked and details.check_in is not None:
        stay = dict(out.get("stay") or {})
        check_in = details.check_in
        check_out = details.check_out
        if check_out is None and details.nights:
            check_out = check_in + timedelta(days=details.nights)
        if check_out is not None and check_out > check_in:
            stay.update(
                check_in=day(check_in),
                check_out=day(check_out),
                nights=(check_out - check_in).days,
                check_in_date=check_in.isoformat(),
                check_out_date=check_out.isoformat(),
            )
        else:
            if str(stay.get("check_in_date") or "") != check_in.isoformat():
                stay.update(check_out=None, nights=None, check_out_date=None)
            stay.update(check_in=day(check_in), check_in_date=check_in.isoformat())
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


def apply_guest_details(
    summary: CustomerSummary | None, details: GuestDetails | None
) -> CustomerSummary | None:
    """`summary` with `details` merged in: latest wins, values not read keep the stored
    ones, admin-edited fields are never touched.

    Dates: both known -> check-in, check-out and nights replaced; check-in only -> check-in
    replaced, and check-out and nights cleared when the check-in changed. Adults and
    children replace the stored counts one by one (party notes stay). Selected rooms replace
    the stored list when any were read. No summary and details make a new one.
    """
    if details is None or details.is_empty():
        return summary
    base = summary or CustomerSummary()
    merged = _merge_data(base.data(), details, base.admin_edited_fields)
    meta = base.model_dump(exclude=set(merged))
    return CustomerSummary.model_validate({**meta, **merged})


def _count(value: int | None) -> str | None:
    return None if value is None else str(value)


def guest_lines(summary: CustomerSummary | None) -> list[tuple[str, str]]:
    """(label, value) for every GUEST_FIELDS line, NOT_GIVEN where the summary has nothing.

    Dates are the real ones when an availability check read them, else the guest's words.
    """
    s = summary or CustomerSummary()
    stay, party = s.stay, s.party
    check_in = check_out = nights = None
    if stay is not None:
        check_in = day(stay.check_in_date) if stay.check_in_date else stay.check_in
        check_out = day(stay.check_out_date) if stay.check_out_date else stay.check_out
        nights = _count(stay.nights)
    values = {
        "Name": s.name,
        "Check-in date": check_in,
        "Nights": nights,
        "Check-out date": check_out,
        "Adults": _count(party.adults) if party else None,
        "Children": _count(party.children) if party else None,
        "Party notes": party.notes if party else None,
        "Selected rooms": ", ".join(s.selected_rooms),
        "Special requests": "; ".join(s.special_requests),
    }
    return [(label, clean(values[label]) if values[label] else NOT_GIVEN) for label in GUEST_FIELDS]


def has_values(summary: CustomerSummary | None) -> bool:
    """Whether any section line has a value."""
    return any(value != NOT_GIVEN for _, value in guest_lines(summary))


def guest_details_section(summary: CustomerSummary | None) -> str:
    """The Guest details section for the system message, ending in a blank line."""
    from .answering import load_prompt  # answering imports this module

    fields = "\n".join(f"{label}: {value}" for label, value in guest_lines(summary))
    return load_prompt()["guest_details_section"].replace("{fields}", fields).strip() + "\n\n"
