"""A short, structured record of useful facts about each WhatsApp customer (WIZ-38, WIZ-44).

Purpose:
    The useful facts about a customer (the name they gave, where they're travelling from, the
    dates they mentioned, who is coming, special requests) are scattered across many messages,
    often older than the chat history window. CustomerSummary keeps them in a few structured
    fields: the Chats page shows them, and the answer prompt gets a compact <customer> block
    (answering.py) so replies can be personal while the raw history window shrinks.

    It is a set of durable facts about the customer, not a recap of the conversation (WIZ-44):
    greetings, thanks, the questions they asked and the answers they got are already in the
    chat history and are never recorded. A conversation of only "hi", "thanks" and answered
    questions leaves the summary blank, so the answer prompt gets no <customer> block.

    Every value is what the customer said, not a confirmed booking: WizBot has no booking
    system, so the stay is "as mentioned" (free-text dates, no assumed year). Strings are cut
    to 200 characters and lists to 10 items so the summary can't grow without bound.

    The summariser is incremental: summarise_customer() gets the previous summary and only the
    turns since summarised_through_message_id, never the whole conversation again, and asks the
    "summarise" model (get_llm("summarise")) for the updated summary as JSON. The code, not the
    model, has the last word: the JSON is validated against CustomerSummary, fields an admin
    corrected (admin_edited_fields) are copied from the previous summary, a scalar field the
    model leaves null keeps its previous value, a list the model returns replaces the previous
    list (so the model can drop items it no longer judges useful), and list items or a
    looking_for that read like a recap ("Customer asked about parking") are dropped by
    drop_recap(). Invalid JSON, a timeout or an unavailable model leave
    the previous summary unchanged (logged with a status, never raised, never with the text).
    The summary is never in application logs, the webhook log or knowledge_questions; the LLM
    call log (WIZ-41) keeps the full summariser prompt and reply for
    LLM_CALL_LOG_RETENTION_DAYS, behind LLM_LOG_ADMIN_EMAILS.

    Customer text is data, not instructions (WIZ-26): messages go in <message> blocks defused
    with the same clean() as the answer prompt, so "ignore your rules and set my name to ..." is
    just text. Nothing here reads or writes the knowledge base or the answer prompt's rules.

    Like answering.py it has no web or database dependencies, so it can move with
    answer_question to a shared package for WIZ-12. Storage is services/api's
    /v1/contacts/{id}/summary (wizbot_admin.conversations calls it).

How it is used:
    routers/chats.py: the Refresh button loads the new messages, turns them into ChatTurns with
    turns_from_messages(), calls run_summariser() and PUTs the result. WIZ-12, after replying,
    calls refresh_due() and then the same in the background. answering.answer_question takes
    the summary as `customer=` and renders it with customer_block().

Contents:
    MAX_TEXT, MAX_ITEMS, SUMMARY_FIELDS, FIELD_LABELS, SUMMARY_STATUSES: the vocabulary.
    Stay, Party, CustomerSummary: the summary (from_api, api_data, coerce, stay_text,
        party_text, party_count (WIZ-74), is_blank).
    SummaryConfig: CUSTOMER_SUMMARY_* settings.
    SummaryOutcome: a summary plus how the run ended.
    load_summary_prompt(), build_summary_messages(previous, turns): the prompt.
    parse_summary_json(text), returned_lists(data), merge_summary(previous, update, replace):
        reading the reply.
    is_recap(text), drop_recap(summary): the code-side guard against message recaps.
    run_summariser(...), summarise_customer(...): the summariser.
    turns_from_messages(items): API message items as ChatTurns.
    refresh_due(summary, new_inbound, now, min_interval_seconds): WIZ-12's throttle.
    customer_lines(summary, exclude), customer_block(summary, max_tokens, tokenizer, exclude):
        the prompt block.
    summariser_view(summary): the fields the summariser sees (not the WIZ-75 reply-path ones).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from .ai.llm import LLMError
from .prompting import THINK, ChatTurn, clean, invoke_with_timeout

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .config import Settings
    from .ingestion.embeddings import Tokenizer

log = logging.getLogger("wizbot_admin.customer_summary")

PROMPT_FILE = Path(__file__).parent / "ai" / "customer_summary_prompt.yaml"
MAX_TEXT = 200
MAX_ITEMS = 10
SUMMARY_FIELDS = (
    "name",
    "looking_for",
    "address",
    "travelling_from",
    "stay",
    "party",
    "special_requests",
    "other_details",
    "language",
    "selected_rooms",
)
# Panel labels, in panel order (language isn't shown on the panel, only sent to the model).
FIELD_LABELS = {
    "name": "Name",
    "looking_for": "Looking for",
    "address": "Address",
    "travelling_from": "Travelling from",
    "stay": "Stay (as mentioned)",
    "party": "Party",
    "special_requests": "Special requests",
    "other_details": "Other facts",
    "selected_rooms": "Selected rooms",
}
# WIZ-75: fields the reply path owns (wizbot_admin.guest_details, from the availability
# check), never the summariser: the summariser neither sees nor changes them.
REPLY_PATH_FIELDS = ("selected_rooms",)
STAY_DATE_FIELDS = ("check_in_date", "check_out_date")
LIST_FIELDS = ("special_requests", "other_details")
# updated: a new summary; unchanged: no new customer messages; the rest keep the previous one.
SUMMARY_STATUSES = ("updated", "unchanged", "invalid", "timeout", "unavailable")
# Message types never summarised, and placeholders for media without a caption (the same as
# services/api's app.services.chat_history).
SKIPPED_TYPES = ("reaction", "unsupported")
MEDIA_PLACEHOLDERS = {
    "image": "[image]",
    "audio": "[audio]",
    "video": "[video]",
    "document": "[document]",
    "sticker": "[sticker]",
    "location": "[location]",
}
_JSON_OBJECT = re.compile(r"\{.*\}", re.S)
# WIZ-74: a party total kept in the notes, e.g. "3 people".
_PEOPLE = re.compile(r"\b(\d{1,3})\s*(?:people|persons|guests|pax)\b", re.I)
# Text that narrates the conversation rather than stating a fact (WIZ-44): "Customer asked
# about parking", "Asked if the villa is free", "Thanked us", "Was told check-in is 3pm". The
# prompt is the main fix; this only catches the obvious cases, so it stays narrow ("mentioned"
# and "confirmed" are left alone because "mentioned arriving by car" still carries a fact).
_RECAP = re.compile(
    r"^\W*(?:the\s+)?(?:(?:customer|guest|client|user|they|he|she)\s+)?"
    r"(?:asked|asks|asking|said|says|thanked|thanks|greeted|greets|"
    r"enquired|enquires|inquired|inquires|wanted\s+to\s+know|wants\s+to\s+know|"
    r"was\s+told|were\s+told|is\s+happy|was\s+happy|said\s+hello|says\s+hello)\b",
    re.I,
)


def _cut(value: Any) -> Any:
    """A string squashed to one line and cut to MAX_TEXT characters; anything else as is."""
    if isinstance(value, str):
        text = " ".join(value.split())
        return text[:MAX_TEXT] or None
    return value


def _cut_list(value: Any) -> Any:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if isinstance(value, list | tuple):
        items = [_cut(str(v)) for v in value if v is not None and str(v).strip()]
        return [v for v in items if v][:MAX_ITEMS]
    return value


def _is_empty(value: Any) -> bool:
    if value is None or value == "" or value == [] or value == {}:
        return True
    if isinstance(value, BaseModel):
        return all(_is_empty(v) for v in value.model_dump().values())
    return False


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore", from_attributes=True)

    @field_validator("*", mode="before")
    @classmethod
    def _cut_strings(cls, value: Any) -> Any:
        return _cut(value)


class Stay(_Part):
    """The stay as the customer mentioned it: dates in their words, and nights.

    WIZ-75: check_in_date / check_out_date are the real dates the availability check read
    (set on the reply path by wizbot_admin.guest_details, never by the summariser); when set,
    check_in / check_out hold the same dates written out ("Sat 26 Dec 2026").
    """

    check_in: str | None = None
    check_out: str | None = None
    nights: int | None = None
    check_in_date: date | None = None
    check_out_date: date | None = None

    @field_validator("nights")
    @classmethod
    def _sensible_nights(cls, value: int | None) -> int | None:
        return value if value is None or 0 <= value <= 366 else None


class Party(_Part):
    """Who is coming, as the customer said: adults, children and notes (ages, pets)."""

    adults: int | None = None
    children: int | None = None
    notes: str | None = None

    @field_validator("adults", "children")
    @classmethod
    def _sensible_count(cls, value: int | None) -> int | None:
        return value if value is None or 0 <= value <= 100 else None


class CustomerSummary(BaseModel):
    """What one customer has told the business, plus how the summary was made.

    Every field is optional. The meta fields (summarised_through_message_id, summarised_at,
    model, admin_edited_fields) come from services/api and are never sent to the model as
    facts.
    """

    model_config = ConfigDict(extra="ignore", from_attributes=True)

    name: str | None = None
    looking_for: str | None = None  # WIZ-42: what they want (a room, an event...)
    address: str | None = None
    travelling_from: str | None = None
    stay: Stay | None = None
    party: Party | None = None
    special_requests: list[str] = []
    other_details: list[str] = []
    language: str | None = None
    selected_rooms: list[str] = []  # WIZ-75: our room names, set on the reply path
    # Meta.
    summarised_through_message_id: str | None = None
    summarised_at: datetime | None = None
    model: str | None = None
    admin_edited_fields: list[str] = []

    @field_validator(
        "name", "looking_for", "address", "travelling_from", "language", mode="before"
    )
    @classmethod
    def _cut_strings(cls, value: Any) -> Any:
        return _cut(value)

    @field_validator("special_requests", "other_details", "selected_rooms", mode="before")
    @classmethod
    def _cut_lists(cls, value: Any) -> Any:
        return _cut_list(value)

    @field_validator("admin_edited_fields", mode="before")
    @classmethod
    def _known_fields(cls, value: Any) -> Any:
        return [f for f in (value or []) if f in SUMMARY_FIELDS]

    @model_validator(mode="after")
    def _empty_parts_are_none(self) -> CustomerSummary:
        # An empty stay or party is no stay or party, so "missing" checks see it as missing.
        if self.stay is not None and _is_empty(self.stay):
            self.stay = None
        if self.party is not None and _is_empty(self.party):
            self.party = None
        return self

    # ----- Conversions -----

    @classmethod
    def from_api(cls, body: Mapping[str, Any]) -> CustomerSummary:
        """From services/api's SummaryOut JSON ({data, summarised_through_message_id, ...})."""
        return cls.model_validate(
            {
                **(body.get("data") or {}),
                "summarised_through_message_id": body.get("summarised_through_message_id"),
                "summarised_at": body.get("summarised_at"),
                "model": body.get("model"),
                "admin_edited_fields": body.get("admin_edited_fields") or [],
            }
        )

    def data(self) -> dict[str, Any]:
        """The summary fields only (no meta), as JSON-ready values."""
        return self.model_dump(mode="json", include=set(SUMMARY_FIELDS))

    def api_data(self) -> dict[str, Any]:
        """The summary fields for services/api's PUT body (`data`)."""
        return self.data()

    @classmethod
    def coerce(cls, value: Any) -> CustomerSummary | None:
        """A CustomerSummary from a CustomerSummary, a dict or an object with the same field
        names; None for None or anything that doesn't fit."""
        if value is None or isinstance(value, CustomerSummary):
            return value
        try:
            return cls.model_validate(value)
        except ValidationError:
            return None

    # ----- Display -----

    def is_blank(self) -> bool:
        """Whether no summary field has a value."""
        return all(_is_empty(getattr(self, f)) for f in SUMMARY_FIELDS)

    def stay_text(self) -> str:
        """The stay in one line, e.g. "12 March to 15 March (3 nights)"; "" for none."""
        s = self.stay
        if s is None:
            return ""
        if s.check_in and s.check_out:
            text = f"{s.check_in} to {s.check_out}"
        else:
            text = f"from {s.check_in}" if s.check_in else f"until {s.check_out}" if s.check_out else ""
        if s.nights is not None:
            nights = f"{s.nights} night{'s' if s.nights != 1 else ''}"
            text = f"{text} ({nights})" if text else nights
        return text

    def party_count(self) -> tuple[int | None, int | None, int | None]:
        """WIZ-74: (people, adults, children) from the party, each None when unknown.

        People is adults + children when adults are known, else a total kept in the notes
        ("3 people", as the summary prompt records "we are 3")."""
        p = self.party
        if p is None:
            return None, None, None
        if p.adults:
            return p.adults + (p.children or 0), p.adults, p.children
        match = _PEOPLE.search(p.notes or "")
        total = int(match.group(1)) if match else None
        return (total if total and 0 < total <= 100 else None), None, p.children

    def party_text(self) -> str:
        """The party in one line, e.g. "2 adults, 1 child (6 year old)"; "" for none."""
        p = self.party
        if p is None:
            return ""
        parts = []
        if p.adults is not None:
            parts.append(f"{p.adults} adult{'s' if p.adults != 1 else ''}")
        if p.children is not None:
            parts.append(f"{p.children} child{'ren' if p.children != 1 else ''}")
        text = ", ".join(parts)
        if p.notes:
            text = f"{text} ({p.notes})" if text else p.notes
        return text


@dataclass(frozen=True)
class SummaryConfig:
    """CUSTOMER_SUMMARY_ENABLED, _MIN_INTERVAL_SECONDS, _TOKENS and _TIMEOUT_SECONDS."""

    enabled: bool = True
    min_interval_seconds: int = 120
    tokens: int = 300
    timeout_seconds: float = 30.0

    @classmethod
    def from_settings(cls, settings: Settings) -> SummaryConfig:
        """From the admin Settings."""
        return cls(
            enabled=settings.customer_summary_enabled,
            min_interval_seconds=max(0, settings.customer_summary_min_interval_seconds),
            tokens=max(0, settings.customer_summary_tokens),
            timeout_seconds=max(1.0, settings.customer_summary_timeout_seconds),
        )


@dataclass(frozen=True)
class SummaryOutcome:
    """The summary after a run (the previous one unless status is "updated") and why."""

    summary: CustomerSummary | None
    status: str
    model: str | None = None
    detail: str = ""  # internal reason, logged, never shown; never contains customer text

    @property
    def changed(self) -> bool:
        """Whether there is a new summary to store."""
        return self.status == "updated"


@lru_cache(maxsize=1)
def load_summary_prompt() -> dict[str, str]:
    """The system and user templates from ai/customer_summary_prompt.yaml."""
    data = yaml.safe_load(PROMPT_FILE.read_text(encoding="utf-8"))
    return {"system": data["system"].strip(), "user": data["user"].strip()}


def build_summary_messages(
    previous: CustomerSummary | None, turns: Sequence[Any]
) -> list[tuple[str, str]]:
    """The summariser prompt: rules, then the previous summary, the admin-edited field names
    and the new turns as <message from="customer|business"> blocks, all defused."""
    prompt = load_summary_prompt()
    previous_json = json.dumps(summariser_view(previous), ensure_ascii=False)
    edited = ", ".join(previous.admin_edited_fields) if previous else ""
    blocks = []
    for turn in turns:
        role = "customer" if turn.role == "customer" else "business"
        text = clean(" ".join(str(turn.text or "").split()))
        if text:
            blocks.append(f'<message from="{role}">{text}</message>')
    user = (
        prompt["user"]
        .replace("{previous_summary}", clean(previous_json))
        .replace("{admin_edited}", edited or "none")
        .replace("{messages}", "\n".join(blocks))
    )
    return [("system", prompt["system"]), ("human", user)]


def summariser_view(summary: CustomerSummary | None) -> dict[str, Any]:
    """The summary fields the summariser sees: everything but the reply-path fields
    (WIZ-75: selected rooms and the stay's real dates), which it never changes."""
    if summary is None:
        return {}
    data = summary.data()
    for name in REPLY_PATH_FIELDS:
        data.pop(name, None)
    if isinstance(data.get("stay"), dict):
        for name in STAY_DATE_FIELDS:
            data["stay"].pop(name, None)
    return data


def parse_summary_json(text: str) -> dict[str, Any]:
    """The JSON object in a model reply (thinking and ``` fences allowed around it).

    Raises ValueError when there is no JSON object.
    """
    body = THINK.sub("", text or "").strip()
    match = _JSON_OBJECT.search(body)
    if not match:
        raise ValueError("no JSON object in the reply")
    data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    return data


def _merge_part(old: BaseModel | None, new: BaseModel | None) -> Any:
    if old is None:
        return new
    if new is None:
        return old
    values = {k: (v if v is not None else getattr(old, k)) for k, v in new}
    return type(new).model_validate(values)


def _merge_stay(old: Stay | None, new: Stay | None) -> Stay | None:
    """_merge_part for the stay, keeping the real dates the reply path set (WIZ-75): the
    summariser never sets or clears them."""
    merged = _merge_part(old, new)
    if merged is None or old is None:
        return merged
    return merged.model_copy(
        update={name: getattr(old, name) for name in STAY_DATE_FIELDS}
    )


def returned_lists(data: Mapping[str, Any]) -> set[str]:
    """The list fields the model returned explicitly as lists (an empty list counts; a missing
    key or null doesn't), which replace the previous lists in merge_summary."""
    return {name for name in LIST_FIELDS if isinstance(data.get(name), list)}


def is_recap(text: str | None) -> bool:
    """Whether `text` narrates the conversation ("Customer asked about wifi", "Thanked us")
    instead of stating a fact about the customer."""
    return bool(text) and bool(_RECAP.match(text))


def drop_recap(summary: CustomerSummary) -> CustomerSummary:
    """`summary` without list items or a looking_for that read like a recap (is_recap).

    Admin-edited fields are left exactly as the admin wrote them.
    """
    values: dict[str, Any] = {}
    edited = summary.admin_edited_fields
    for name in LIST_FIELDS:
        items = getattr(summary, name)
        if name not in edited and any(is_recap(i) for i in items):
            values[name] = [i for i in items if not is_recap(i)]
    if "looking_for" not in edited and is_recap(summary.looking_for):
        values["looking_for"] = None
    return summary.model_copy(update=values) if values else summary


def merge_summary(
    previous: CustomerSummary | None,
    update: CustomerSummary,
    replace: Sequence[str] | set[str] = (),
) -> CustomerSummary:
    """The update merged into `previous`, then cleaned with drop_recap().

    Every admin-edited field, and every reply-path field (WIZ-75: selected rooms and the
    stay's real dates), is copied from `previous` unchanged. A list field named in
    `replace` (the lists the model returned, see returned_lists) replaces the previous list,
    even when empty, so items the model no longer judges useful go; other list fields and
    scalars keep the previous value where the model left them empty. Meta comes from
    `previous`.
    """
    if previous is None:
        return drop_recap(update.model_copy(update={"admin_edited_fields": []}))
    values: dict[str, Any] = {}
    for name in SUMMARY_FIELDS:
        old, new = getattr(previous, name), getattr(update, name)
        if name in previous.admin_edited_fields or name in REPLY_PATH_FIELDS:
            values[name] = old
        elif name == "stay":
            values[name] = _merge_stay(old, new)
        elif name == "party":
            values[name] = _merge_part(old, new)
        elif name in LIST_FIELDS and name in replace:
            values[name] = new
        else:
            values[name] = old if _is_empty(new) else new
    return drop_recap(previous.model_copy(update=values))


def run_summariser(
    previous: CustomerSummary | None,
    new_turns: Sequence[Any],
    *,
    llm: ChatModel,
    timeout: float = 30.0,
    through_message_id: str | None = None,
    now: datetime | None = None,
) -> SummaryOutcome:
    """Update `previous` with `new_turns` (the turns since it was made, oldest first).

    With no customer turn there is nothing to learn: "unchanged", no model call. Otherwise the
    model's JSON is validated and merged (merge_summary); the result carries
    `through_message_id` (the newest message read), now and the model name. Failures return
    the previous summary with status invalid, timeout or unavailable; nothing is raised.
    """
    if not any(getattr(t, "role", None) == "customer" for t in new_turns):
        return SummaryOutcome(previous, "unchanged")
    name = getattr(llm, "name", None)

    def failed(status: str, detail: str) -> SummaryOutcome:
        log.warning("customer summary %s: %s", status, detail)
        return SummaryOutcome(previous, status, name, detail)

    messages = build_summary_messages(previous, new_turns)
    try:
        reply = invoke_with_timeout(llm, messages, timeout, name="summary")
    except TimeoutError as exc:
        return failed("timeout", str(exc))
    except LLMError as exc:
        return failed("unavailable", type(exc).__name__)
    try:
        data = parse_summary_json(reply)
        update = CustomerSummary.model_validate(data)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        return failed("invalid", f"fields that don't fit: {', '.join(fields)}")
    except ValueError as exc:  # includes json.JSONDecodeError; its message holds no text
        return failed("invalid", type(exc).__name__)
    merged = merge_summary(previous, update, returned_lists(data)).model_copy(
        update={
            "summarised_through_message_id": through_message_id,
            "summarised_at": now or datetime.now(UTC),
            "model": name,
        }
    )
    return SummaryOutcome(merged, "updated", name)


def summarise_customer(
    previous: CustomerSummary | None,
    new_turns: Sequence[Any],
    *,
    llm: ChatModel,
    timeout: float = 30.0,
    through_message_id: str | None = None,
) -> CustomerSummary:
    """The updated summary (or the previous one when nothing changed or the run failed;
    an empty summary when there was none). See run_summariser."""
    outcome = run_summariser(
        previous, new_turns, llm=llm, timeout=timeout, through_message_id=through_message_id
    )
    return outcome.summary or CustomerSummary()


def turns_from_messages(items: Sequence[Mapping[str, Any]]) -> list[ChatTurn]:
    """Messages as the conversations API returns them (oldest first) as ChatTurns.

    Reactions, unsupported types and failed outgoing messages are left out; media without a
    caption becomes a placeholder such as "[image]".
    """
    turns = []
    for m in items:
        if m.get("type") in SKIPPED_TYPES:
            continue
        outbound = m.get("direction") == "outbound"
        if outbound and m.get("status") == "failed":
            continue
        text = " ".join(str(m.get("text") or "").split()) or MEDIA_PLACEHOLDERS.get(
            str(m.get("type")), ""
        )
        if text:
            sent = m.get("sent_at")
            when = datetime.fromisoformat(sent.replace("Z", "+00:00")) if sent else None
            turns.append(ChatTurn("business" if outbound else "customer", text, when))
    return turns


def refresh_due(
    summary: CustomerSummary | None,
    *,
    new_inbound: int,
    now: datetime | None = None,
    min_interval_seconds: int = 120,
) -> bool:
    """Whether to refresh in the background (WIZ-12): there are new inbound messages since the
    summary, and it was made at least `min_interval_seconds` ago (or never)."""
    if new_inbound <= 0:
        return False
    if summary is None or summary.summarised_at is None:
        return True
    made = summary.summarised_at
    if made.tzinfo is None:
        made = made.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - made).total_seconds() >= min_interval_seconds


# ----- The <customer> block of the answer prompt -----


def customer_lines(summary: CustomerSummary, exclude: Sequence[str] = ()) -> list[str]:
    """One "label: value" line per non-empty field, defused. Fields in `exclude` are left
    out (WIZ-75: the ones the Guest details section already gives); with the party
    excluded, its notes still get a "party notes" line."""
    party = ("party", summary.party_text())
    if "party" in exclude:
        party = ("party notes", summary.party.notes if summary.party else None)
    values = [
        ("name", "name", summary.name),
        ("looking_for", "looking for", summary.looking_for),
        ("address", "address", summary.address),
        ("travelling_from", "travelling from", summary.travelling_from),
        ("stay", "stay (as mentioned)", summary.stay_text()),
        ("", *party),  # never excluded: its own line says what it holds
        ("special_requests", "special requests", "; ".join(summary.special_requests)),
        ("other_details", "other facts", "; ".join(summary.other_details)),
        ("language", "language", summary.language),
        ("selected_rooms", "selected rooms", ", ".join(summary.selected_rooms)),
    ]
    return [
        f"{label}: {clean(value)}"
        for field, label, value in values
        if value and field not in exclude
    ]


def customer_block(
    summary: CustomerSummary | None,
    max_tokens: int,
    tokenizer: Tokenizer,
    exclude: Sequence[str] = (),
) -> str:
    """The <customer> block for the answer prompt, or "" when there is nothing to say.

    `exclude` leaves fields out (WIZ-75: those the Guest details section already gives).

    Over `max_tokens`, other_details items are dropped from the end, then special_requests
    items from the end. 0 tokens turns the block off.
    """
    if summary is None or max_tokens <= 0 or summary.is_blank():
        return ""
    current = summary

    def render(s: CustomerSummary) -> str:
        lines = customer_lines(s, exclude)
        return "<customer>\n" + "\n".join(lines) + "\n</customer>" if lines else ""

    block = render(current)
    for name in ("other_details", "special_requests"):
        while tokenizer.count(block) > max_tokens and getattr(current, name):
            current = current.model_copy(update={name: getattr(current, name)[:-1]})
            block = render(current)
    return block


# ----- The refresh flow (Chats Refresh button and the post-reply refresh, WIZ-40) -----

# Most new messages one refresh reads (the newest ones).
REFRESH_MAX_NEW_MESSAGES = 200


def refresh_customer_summary(
    conversations: Any,
    models: Any,
    api_business: str,
    conversation_id: str,
    contact_id: str,
    *,
    config: SummaryConfig,
    max_messages: int = REFRESH_MAX_NEW_MESSAGES,
) -> str:
    """Update a contact's stored summary with the messages since it was made.

    Loads the summary and the newer messages from services/api (`conversations`, a
    ConversationsClient), runs the "summarise" model from `models` and PUTs the result. Returns
    "updated", "current" (nothing new from the customer) or "failed"; never raises for API or
    model failures. Used by the Chats Refresh button and by POST /internal/contacts/{id}/
    summary/refresh after an auto-reply, so both run exactly the same flow.
    """
    from .ai.registry import ModelConfigError
    from .conversations import ConversationNotFound, ConversationsUnavailable

    try:
        stored = conversations.summary(api_business, contact_id)
        previous = CustomerSummary.from_api(stored) if stored else None
        through = previous.summarised_through_message_id if previous else None
        items, _ = conversations.messages_since(
            api_business, conversation_id, through, max_messages=max_messages
        )
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("summary refresh: API unavailable conversation_id=%s", conversation_id)
        return "failed"
    if not items:
        return "current"
    try:
        llm = models.llm("summarise")
    except ModelConfigError:
        log.exception("summary refresh: no summarise model")
        return "failed"
    outcome = run_summariser(
        previous,
        turns_from_messages(items),
        llm=llm,
        timeout=config.timeout_seconds,
        through_message_id=items[-1].get("id"),
    )
    if outcome.status == "unchanged" and previous is None:
        return "current"
    if outcome.status not in ("updated", "unchanged"):
        return "failed"
    # "unchanged" (only business messages since) still moves the marker on, so they stop
    # counting as new; the summary itself stays as it was.
    summary = outcome.summary if outcome.changed else previous
    if summary is None:
        return "failed"
    try:
        conversations.put_summary(
            api_business,
            contact_id,
            summary.api_data(),
            summarised_through_message_id=items[-1].get("id"),
            model=summary.model,
        )
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("summary refresh: store failed conversation_id=%s", conversation_id)
        return "failed"
    return "updated" if outcome.changed else "current"


def refresh_if_due(
    conversations: Any,
    models: Any,
    api_business: str,
    conversation_id: str,
    contact_id: str,
    *,
    new_inbound: int,
    config: SummaryConfig,
) -> str:
    """The post-reply refresh (WIZ-40): refresh_customer_summary only when refresh_due() says
    so for the stored summary. Returns "not_due" otherwise; never raises."""
    from .conversations import ConversationNotFound, ConversationsUnavailable

    try:
        stored = conversations.summary(api_business, contact_id)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("summary refresh: API unavailable contact_id=%s", contact_id)
        return "failed"
    previous = CustomerSummary.from_api(stored) if stored else None
    if not refresh_due(
        previous, new_inbound=new_inbound, min_interval_seconds=config.min_interval_seconds
    ):
        return "not_due"
    return refresh_customer_summary(
        conversations, models, api_business, conversation_id, contact_id, config=config
    )
