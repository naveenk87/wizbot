"""Presentation helpers for the Chats page (WIZ-27): names, previews, labels and times.

Purpose:
    Turns the messaging API's conversation and message JSON (see wizbot_admin.conversations)
    into what the three panels show: a contact's display name (name, else number), a one-line
    preview of the last message, a label for non-text messages ("Image", "Document"), the
    delivery status of outbound messages, and short timestamps.

How it is used:
    wizbot_admin.main registers these as Jinja2 filters and globals for the templates in
    templates/chats/. They are plain functions over dicts, so tests call them directly too.

Contents:
    TYPE_LABELS, STATUS_LABELS: labels for message types and delivery statuses.
    display_name(contact), initial(contact): how a contact is named and its avatar letter.
    type_label(message), preview(message): a non-text placeholder and a list preview.
    status_label(message): the outbound delivery status label, or "" for inbound.
    parse_time(value), short_time(value), list_time(value, now), iso(value): timestamps.
    format_number(wa_id): a WhatsApp number with a leading "+".
    ago(value, now): "just now", "5 minutes ago", "2 days ago" (the Stage section, WIZ-39).
    nice_date(value): an ISO date as "12 Mar 2027".
    age_words(seconds): a duration as "4 minutes", "2 hours" (calendar data age, WIZ-47).
    reply_note(message): the muted line under a customer message whose auto-reply was skipped,
        failed or sent the fallback (WIZ-40), or "".
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

TYPE_LABELS = {
    "image": "Image",
    "audio": "Audio",
    "video": "Video",
    "document": "Document",
    "sticker": "Sticker",
    "location": "Location",
    "interactive": "Interactive reply",
    "reaction": "Reaction",
    "unsupported": "Unsupported message",
}

STATUS_LABELS = {
    "pending": "Sending",
    "sent": "Sent",
    "delivered": "Delivered",
    "read": "Read",
    "failed": "Failed",
}


def format_number(wa_id: str | None) -> str:
    """A WhatsApp number (digits only, as the API stores it) with a leading "+"."""
    if not wa_id:
        return ""
    return wa_id if wa_id.startswith("+") else f"+{wa_id}"


def display_name(contact: dict[str, Any] | None) -> str:
    """The contact's WhatsApp profile name, falling back to their number."""
    contact = contact or {}
    name = (contact.get("name") or "").strip()
    return name or format_number(contact.get("wa_id")) or "Unknown"


def initial(contact: dict[str, Any] | None) -> str:
    """The letter shown in the contact's avatar ("#" when they only have a number)."""
    contact = contact or {}
    name = (contact.get("name") or "").strip()
    return name[:1].upper() if name else "#"


def type_label(message: dict[str, Any] | None) -> str:
    """A placeholder for a non-text message ("Image", "Document: invoice.pdf"), else ""."""
    if not message or message.get("type") in (None, "text"):
        return ""
    label = TYPE_LABELS.get(message["type"], str(message["type"]).capitalize())
    media = message.get("media") or {}
    if message["type"] == "document" and media.get("filename"):
        return f"{label}: {media['filename']}"
    return label


def preview(message: dict[str, Any] | None) -> str:
    """One line for the users list: the text, or the type label, prefixed "You: " if outbound."""
    if not message:
        return "No messages yet"
    text = (message.get("text") or "").strip()
    label = type_label(message)
    body = f"{label}: {text}" if label and text else (text or label)
    body = " ".join(body.split())
    return f"You: {body}" if message.get("direction") == "outbound" else body


def status_label(message: dict[str, Any]) -> str:
    """The delivery status of an outbound message ("Delivered"), or "" for inbound ones."""
    if message.get("direction") != "outbound":
        return ""
    return STATUS_LABELS.get(message.get("status") or "", "")


def parse_time(value: str | datetime | None) -> datetime | None:
    """An ISO 8601 string (or datetime) from the API as an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def short_time(value: str | datetime | None) -> str:
    """"24 Nov 2026, 12:05" in UTC. The page's script rewrites it in the viewer's time zone."""
    dt = parse_time(value)
    return dt.strftime("%-d %b %Y, %H:%M") if dt else ""


def list_time(value: str | datetime | None, now: datetime | None = None) -> str:
    """The time for a users-list row: "12:05" today, "24 Nov" this year, else "24/11/2025"."""
    dt = parse_time(value)
    if dt is None:
        return ""
    now = now or datetime.now(timezone.utc)
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    if dt.year == now.year:
        return dt.strftime("%-d %b")
    return dt.strftime("%d/%m/%Y")


def iso(value: str | datetime | None) -> str:
    """The timestamp as ISO 8601 UTC, for <time datetime="...">."""
    dt = parse_time(value)
    return dt.isoformat().replace("+00:00", "Z") if dt else ""


def ago(value: str | datetime | None, now: datetime | None = None) -> str:
    """How long ago a timestamp was, in words: "just now", "1 minute ago", "3 days ago"."""
    dt = parse_time(value)
    if dt is None:
        return ""
    seconds = int(((now or datetime.now(timezone.utc)) - dt).total_seconds())
    if seconds < 60:
        return "just now"
    for size, unit in ((86400 * 365, "year"), (86400 * 30, "month"), (86400, "day"),
                       (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def age_words(seconds: int | None) -> str:
    """A number of seconds as "under a minute", "4 minutes", "2 hours" or "3 days"."""
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "under a minute"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'}"
    return "under a minute"  # pragma: no cover


def nice_date(value: str | date | None) -> str:
    """An ISO date (2027-03-12) as "12 Mar 2027"; "" when missing or not a date."""
    if not value:
        return ""
    try:
        d = value if isinstance(value, date) else date.fromisoformat(str(value))
    except ValueError:
        return ""
    return d.strftime("%-d %b %Y")


# The muted line under a customer message (WIZ-40), by the auto-reply job's skip reason.
SKIP_NOTES = {
    "disabled": "Not answered: auto-replies off",
    "paused": "Not answered: auto-replies paused for this chat",
    "unsupported_type": "Not answered: no text to answer",
    "stale": "Not answered: too old when picked up",
    "rate_limited": "Not answered: reply limit for this chat reached",
    "fallback_cooldown": "Not answered: nothing in the knowledge base (fallback sent recently)",
    "repeated": "Not answered: the reply was the same as our last message",
}
FALLBACK_NOTES = {
    "nothing_relevant": "Sent fallback: nothing in the knowledge base",
    "no_answer": "Sent fallback: the knowledge base doesn't cover this",
}


# WIZ-77: why a chat's auto-replies are paused (services/api auto_reply_paused_reason).
PAUSE_REASONS = {
    "handoff:asked_for_human": "customer asked for a person",
    "handoff:rude": "customer was rude",
    "handoff:agitated": "customer was upset or angry",
    "handoff:unhappy_with_reply": "customer was unhappy with a reply",
    "handoff:other": "customer needs a person",
    "team_replied": "team replied from WhatsApp",
    "admin": "by an admin",
}


def pause_reason(reason: str | None) -> str:
    """Why a chat is paused, in words: "customer asked for a person"; "" when not known (a
    chat paused before WIZ-77, or an unknown reason)."""
    if not reason:
        return ""
    if reason in PAUSE_REASONS:
        return PAUSE_REASONS[reason]
    return PAUSE_REASONS["handoff:other"] if reason.startswith("handoff:") else ""


def needs_person(conversation: dict[str, Any] | None) -> bool:
    """Whether the chat is paused because the bot handed it to the team (WIZ-77), for the
    "Needs a person" marker on the chat list."""
    conversation = conversation or {}
    return bool(conversation.get("auto_reply_paused")) and str(
        conversation.get("auto_reply_paused_reason") or ""
    ).startswith("handoff:")


def reply_note(message: dict[str, Any] | None) -> str:
    """Why a customer message got no auto-reply, or got the fallback; "" when it was answered,
    is still waiting, or was answered together with a later message (superseded)."""
    reply = (message or {}).get("reply") or {}
    status = reply.get("status")
    if status == "skipped":
        return SKIP_NOTES.get(reply.get("skip_reason") or "", "")
    if reply.get("reply_kind") == "handoff":
        return "Handed to the team: auto-replies paused for this chat"
    if reply.get("reply_kind") == "fallback":
        return FALLBACK_NOTES.get(
            reply.get("answer_status") or "", "Sent fallback: answers were unavailable"
        )
    if status == "failed":
        return "Not answered: auto-reply failed"
    return ""
