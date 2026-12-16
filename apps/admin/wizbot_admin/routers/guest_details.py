"""The Chats panel's Guest details section and its Edit form (WIZ-75).

Purpose:
    The details panel of a chat shows the guest's details stored against the chat (name,
    check-in, nights, check-out, adults, children, people, selected rooms, special requests),
    the same values every WhatsApp reply's Guest details section gets. Auto-replies fill them
    from the guest's messages; an admin can correct them here (POST
    /chats/{id}/guest-details: only the changed fields are PATCHed, and they become
    admin-edited, so replies never overwrite them) or clear them (POST
    /chats/{id}/guest-details/clear). Values are services/api's
    /v1/contacts/{id}/guest-details.

How it is used:
    main.create_app includes `router` (via ROUTERS). routers/chats.py's chats_view calls
    guest_context() for the panel; templates/chats/_guest_details.html renders it.

Contents:
    GUEST_NOTICES: what the panel says after an action (?guest=<key>).
    GuestFormError, parse_guest_form(form, current): the Edit form's changed fields, checked.
    guest_context(request, api_business, contact_id): the section's data.
    router: POST /chats/{conversation_id}/guest-details and .../guest-details/clear.
"""

from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..conversations import ConversationNotFound, ConversationsUnavailable
from ..deps import current_user
from ..guest_details import LABELS, MAX_ITEMS, MAX_TEXT, NOT_GIVEN, GuestDetails, guest_lines
from ..models import AdminUser

log = logging.getLogger("wizbot_admin.guest_details")

router = APIRouter()

GUEST_NOTICES = {
    "saved": "Guest details saved.",
    "cleared": "Guest details cleared.",
    "failed": "That didn't work, and the guest details are unchanged. Try again in a minute.",
}


class GuestFormError(ValueError):
    """A Guest details Edit form value the admin needs to fix."""


def _text(form, name: str) -> str | None:
    value = " ".join(str(form.get(name) or "").split())
    if len(value) > MAX_TEXT:
        raise GuestFormError(f"Keep each entry under {MAX_TEXT} characters.")
    return value or None


def _number(form, name: str, low: int, high: int) -> int | None:
    raw = str(form.get(name) or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise GuestFormError(f"Enter {LABELS[name].lower()} as a whole number.")
    return int(raw)


def _date(form, name: str) -> str | None:
    raw = str(form.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise GuestFormError(f"Enter the {LABELS[name].lower()} as a date.") from exc


def _lines(form, name: str) -> list[str]:
    items = [" ".join(line.split()) for line in str(form.get(name) or "").splitlines()]
    items = [i for i in items if i]
    if len(items) > MAX_ITEMS:
        raise GuestFormError(f"Keep each list to {MAX_ITEMS} lines.")
    if any(len(i) > MAX_TEXT for i in items):
        raise GuestFormError(f"Keep each entry under {MAX_TEXT} characters.")
    return items


def parse_guest_form(form, current: GuestDetails | None) -> dict:
    """The fields the Edit form changed, as PATCH values (None clears a field).

    Only changed fields are sent, so only those are marked admin-edited. Raises
    GuestFormError for a value over the caps, a bad number or date, or check-out not after
    check-in.
    """
    values = {
        "name": _text(form, "name"),
        "check_in": _date(form, "check_in"),
        "check_out": _date(form, "check_out"),
        "nights": _number(form, "nights", 1, 366),
        "adults": _number(form, "adults", 0, 100),
        "children": _number(form, "children", 0, 100),
        "party_size": _number(form, "party_size", 1, 100),
        "selected_rooms": _lines(form, "selected_rooms"),
        "special_requests": _lines(form, "special_requests"),
    }
    if values["check_in"] and values["check_out"] and values["check_out"] <= values["check_in"]:
        raise GuestFormError("The check-out date must be after the check-in date.")
    before = (current or GuestDetails()).data()
    return {k: v for k, v in values.items() if v != before[k]}


def guest_context(request: Request, api_business: str, contact_id: str) -> dict:
    """The Guest details section's data: the stored details (None for none yet)."""
    try:
        stored = request.app.state.conversations.guest_details(api_business, contact_id)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("guest details API unavailable")
        return {"guest_unavailable": True}
    return {
        "guest": GuestDetails.from_api(stored) if stored else None,
        "guest_lines": guest_lines,
        "not_given": NOT_GIVEN,
        "guest_field_for": {label: name for name, label in LABELS.items()},
    }


def _target(request: Request, user: AdminUser, conversation_id: str):
    """(api business, contact id) for an action, or an error response."""
    api_business = request.app.state.settings.api_business_id_for(user.business_id)
    if api_business is None:
        return None, HTMLResponse("Not found.", status_code=404)
    try:
        conversation = request.app.state.conversations.conversation(api_business, conversation_id)
    except ConversationNotFound:
        return None, HTMLResponse("Conversation not found.", status_code=404)
    except ConversationsUnavailable:
        log.exception("conversations API unavailable conversation_id=%s", conversation_id)
        return None, HTMLResponse("Chats are unavailable right now.", status_code=503)
    return (api_business, conversation["contact"]["id"]), None


def _back(conversation_id: str, notice: str) -> RedirectResponse:
    return RedirectResponse(f"/chats/{conversation_id}?guest={notice}#details", status_code=303)


@router.post("/chats/{conversation_id}/guest-details", response_class=HTMLResponse)
async def chat_guest_details_edit(
    request: Request, conversation_id: str, user: AdminUser = Depends(current_user)
):
    """Save the admin's corrections to the guest details, then show the chat again."""
    from .chats import chats_view  # chats imports this module

    target, error = _target(request, user, conversation_id)
    if error:
        return error
    api_business, contact_id = target
    conversations = request.app.state.conversations
    form = await request.form()
    try:
        stored = conversations.guest_details(api_business, contact_id)
        changes = parse_guest_form(form, GuestDetails.from_api(stored) if stored else None)
        if changes:
            conversations.patch_guest_details(api_business, contact_id, changes)
    except GuestFormError as e:
        return chats_view(
            request, user, conversation_id, "", status_code=422, guest_error=str(e),
            guest_editing=True,
        )
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("guest details edit: API unavailable conversation_id=%s", conversation_id)
        return _back(conversation_id, "failed")
    return _back(conversation_id, "saved")


@router.post("/chats/{conversation_id}/guest-details/clear", response_class=HTMLResponse)
def chat_guest_details_clear(
    request: Request, conversation_id: str, user: AdminUser = Depends(current_user)
):
    """Delete the guest details, then show the chat again."""
    target, error = _target(request, user, conversation_id)
    if error:
        return error
    api_business, contact_id = target
    try:
        request.app.state.conversations.delete_guest_details(api_business, contact_id)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("guest details clear: API unavailable conversation_id=%s", conversation_id)
        return _back(conversation_id, "failed")
    return _back(conversation_id, "cleared")
