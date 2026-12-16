"""Chats page routes (WIZ-27): the three-panel page, its scroll fragments, and media.

Purpose:
    Shows a business's WhatsApp users, one user's messages and their contact details. All data
    comes from the messaging API (WIZ-11) through app.state.conversations, scoped to the API
    business that settings.api_business_id_for maps the admin's business to.

    The details panel's Stage section (WIZ-39) shows where the customer is in their journey
    (enquirer, booked guest, current occupant, past guest), the business's confirmed stay
    dates, who changed it and when, and a form that sets it through PUT /v1/contacts/{id}/stage.
    It is hidden when CUSTOMER_STAGES_ENABLED is false. Only the admin (here) and the API's
    date job change a stage; nothing the customer writes does.

    The Guest details section (WIZ-75, routers/guest_details.py) is the panel's main block
    (WIZ-76): every detail stored against the chat that each WhatsApp reply's prompt gets
    (name, dates, party, selected rooms, special requests), "Not given yet" where unknown,
    when they last changed, with Edit and Clear.

    The customer summary (WIZ-38/44) is not on the panel (WIZ-76, Naveen 2026-12-16): it
    still feeds the <customer> block of replies and auto-replies refresh it in the background
    (routers/internal.py), but the admin no longer sees, refreshes, edits or clears it here.

    Auto-replies (WIZ-40): an On/Off switch at the top of the chats list turns WhatsApp
    auto-replies on or off for the whole business (PUT /v1/auto-replies; new businesses start
    off, and AUTO_REPLY_ENABLED=false in services/api overrides it), and the details panel has
    "Pause auto-replies for this chat" above Stage. Bot replies carry an "Auto-reply" tag and
    customer messages that weren't answered say why.

    Welcome line (WIZ-42): under the switch, "Welcome message" opens a form for the line that
    starts the first auto-reply to a new enquirer (wizbot_admin.greeting). It is stored on the
    admin's businesses row: never set shows and uses REPLY_GREETING; saved empty turns it off;
    "Use the default" goes back to REPLY_GREETING.

How it is used:
    main.create_app includes `router`. /chats/_rows and /chats/media/{media_id} are declared
    before /chats/{conversation_id} so they match first; keep that order.

Contents:
    CHATS_PAGE_SIZE, MESSAGES_PAGE_SIZE: how many users and messages one page loads.
    router: GET /chats, /chats/_rows, /chats/media/{media_id}, /chats/{conversation_id},
    /chats/{conversation_id}/_older, POST /chats/auto-replies, POST /chats/greeting (WIZ-42),
    POST /chats/{conversation_id}/
    auto-reply, POST /chats/{conversation_id}/stage, and POST
    /chats/{conversation_id}/ai-history (WIZ-43: clear or restore what the AI sees).
    parse_stage_form(form): the Stage form's values, checked.
    chats_view(request, user, conversation_id, q): build the full three-panel page.
"""

from __future__ import annotations

import logging
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask

from sqlalchemy import select

from ..conversations import ConversationNotFound, ConversationsUnavailable, MediaNotReady
from ..deps import current_user
from ..greeting import MAX_GREETING_CHARS, business_greeting, clean_greeting
from ..models import AdminUser, Business
from ..stages import DATED_STAGES, STAGES
from ..templating import render
from .guest_details import GUEST_NOTICES, guest_context

log = logging.getLogger("wizbot_admin")

router = APIRouter()

CHATS_PAGE_SIZE = 30
MESSAGES_PAGE_SIZE = 50
# What the Availability section calls each check result (WIZ-47).
AVAILABILITY_LABELS = {
    "free": "Rooms free",
    "none_free": "Nothing free",
    "unconfirmed": "Couldn't check (calendar data out of date)",
    "dates_needed": "Asked for dates",
}


# What the page says after an auto-reply switch or pause (?auto_replies= / ?auto_reply=).
AUTO_REPLY_NOTICES = {
    "on": "Auto-replies are on.",
    "off": "Auto-replies are off.",
    "paused": "Auto-replies paused for this chat.",
    "resumed": "Auto-replies resumed for this chat.",
    "failed": "That didn't work. Try again in a minute.",
}
# What the panel says after clearing or restoring the AI history (?ai_history=<key>, WIZ-43).
AI_HISTORY_NOTICES = {
    "cleared": "AI history cleared. The next reply starts fresh.",
    "restored": "AI history restored.",
    "failed": "That didn't work, and the AI history is unchanged. Try again in a minute.",
}
# What the page says after saving the welcome line (?greeting=<key>).
GREETING_NOTICES = {
    "saved": "Welcome message saved.",
    "off": "Welcome message turned off.",
    "default": "Welcome message set back to the default.",
}


def _api_business(request: Request, user: AdminUser) -> str | None:
    return request.app.state.settings.api_business_id_for(user.business_id)


def _chats_render(request: Request, status_code: int = 200, **context):
    return render(request, "chats/page.html", status_code, **context)


@router.get("/chats", response_class=HTMLResponse)
def chats_page(request: Request, q: str = "", user: AdminUser = Depends(current_user)):
    """The users list, with no chat selected."""
    return chats_view(request, user, None, q.strip())


@router.get("/chats/_rows", response_class=HTMLResponse)
def chats_rows(
    request: Request,
    cursor: str = "",
    q: str = "",
    selected: str = "",
    user: AdminUser = Depends(current_user),
):
    """The next page of the users list, as HTML rows for the page's script to append."""
    api_business = _api_business(request, user)
    if api_business is None:
        return HTMLResponse("", status_code=404)
    try:
        page = request.app.state.conversations.conversations(
            api_business, cursor=cursor or None, q=q.strip() or None, limit=CHATS_PAGE_SIZE
        )
    except ConversationsUnavailable:
        log.exception("conversations API unavailable")
        return HTMLResponse("", status_code=503)
    resp = render(request, "chats/_rows.html", page=page, q=q.strip(), selected_id=selected)
    resp.headers["X-Chats-Fragment"] = "rows"
    return resp


@router.get("/chats/media/{media_id}")
def chats_media(request: Request, media_id: str, user: AdminUser = Depends(current_user)):
    """Open a message's media: redirect to its signed URL, or stream it from the API."""
    conversations = request.app.state.conversations
    api_business = _api_business(request, user)
    if api_business is None:
        return HTMLResponse("Media not found.", status_code=404)
    try:
        media = conversations.media(api_business, media_id)
        url = str(media.get("url") or "")
        if url.startswith(("https://", "http://")):
            return RedirectResponse(url, status_code=302)
        upstream = conversations.open_media(url)
    except ConversationNotFound:
        return HTMLResponse("Media not found.", status_code=404)
    except MediaNotReady:
        return HTMLResponse("This file is still downloading. Try again shortly.", status_code=409)
    except ConversationsUnavailable:
        log.exception("media unavailable media_id=%s", media_id)
        return HTMLResponse("Media is unavailable right now.", status_code=503)
    headers = {"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}
    filename = media.get("filename")
    if filename:
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(filename)}"
    return StreamingResponse(
        upstream.iter_bytes(),
        media_type=upstream.headers.get("content-type")
        or media.get("mime_type")
        or "application/octet-stream",
        headers=headers,
        background=BackgroundTask(upstream.close),
    )


def _safe_back(raw: str) -> str:
    """A /chats path to return to after a form; anything else goes to /chats."""
    path = str(raw or "")
    if path.startswith("/chats") and not path.startswith("//") and "\\" not in path:
        return path
    return "/chats"


@router.post("/chats/auto-replies", response_class=HTMLResponse)
async def chats_auto_replies_submit(request: Request, user: AdminUser = Depends(current_user)):
    """Turn the business's auto-replies on or off (WIZ-40), then show the page again."""
    api_business = _api_business(request, user)
    if api_business is None:
        return HTMLResponse("Not found.", status_code=404)
    form = await request.form()
    enabled = str(form.get("enabled") or "") == "on"
    back = _safe_back(str(form.get("next") or ""))
    try:
        request.app.state.conversations.set_auto_replies(
            api_business, enabled, updated_by=user.id
        )
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("auto-reply switch unavailable")
        notice = "failed"
    else:
        notice = "on" if enabled else "off"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(f"{back}{sep}auto_replies={notice}", status_code=303)


@router.post("/chats/greeting", response_class=HTMLResponse)
async def chats_greeting_submit(request: Request, user: AdminUser = Depends(current_user)):
    """Save the business's welcome line (WIZ-42), then show the page again."""
    form = await request.form()
    back = _safe_back(str(form.get("next") or ""))
    if str(form.get("action") or "") == "default":
        value, notice = None, "default"
    else:
        value = clean_greeting(str(form.get("greeting") or ""))
        notice = "saved" if value else "off"
    with request.app.state.session_factory() as db:
        business = db.get(Business, user.business_id)
        if business is None:
            return HTMLResponse("Not found.", status_code=404)
        business.greeting = value
        db.commit()
    sep = "&" if "?" in back else "?"
    return RedirectResponse(f"{back}{sep}greeting={notice}", status_code=303)


def _greeting_context(request: Request, user: AdminUser) -> dict:
    """The welcome line form's values: the line in use and whether it is the default."""
    with request.app.state.session_factory() as db:
        business = db.get(Business, user.business_id)
        stored = business.greeting if business is not None else None
    return {
        "greeting": business_greeting(stored, request.app.state.settings.reply_greeting),
        "greeting_is_default": stored is None,
        "greeting_max": MAX_GREETING_CHARS,
        "greeting_notice": GREETING_NOTICES.get(request.query_params.get("greeting") or ""),
    }


@router.get("/chats/{conversation_id}", response_class=HTMLResponse)
def chat_page(
    request: Request,
    conversation_id: str,
    q: str = "",
    user: AdminUser = Depends(current_user),
):
    """The users list with one chat open."""
    return chats_view(request, user, conversation_id, q.strip())


@router.get("/chats/{conversation_id}/_older", response_class=HTMLResponse)
def chat_older(
    request: Request,
    conversation_id: str,
    cursor: str = "",
    user: AdminUser = Depends(current_user),
):
    """The page of messages before `cursor`, as HTML for the page's script to prepend."""
    api_business = _api_business(request, user)
    if api_business is None or not cursor:
        return HTMLResponse("", status_code=404)
    try:
        page = request.app.state.conversations.messages(
            api_business, conversation_id, cursor=cursor, limit=MESSAGES_PAGE_SIZE
        )
    except ConversationNotFound:
        return HTMLResponse("", status_code=404)
    except ConversationsUnavailable:
        log.exception("conversations API unavailable")
        return HTMLResponse("", status_code=503)
    resp = render(request, "chats/_messages.html", messages=page, conversation_id=conversation_id)
    resp.headers["X-Chats-Fragment"] = "messages"
    return resp


def chats_view(
    request: Request,
    user: AdminUser,
    conversation_id: str | None,
    q: str,
    status_code: int = 200,
    **extra,
):
    """The three-panel page: users list, the selected user's messages, and their details.

    `extra` goes to the template (the Stage form's error and values after a failed save).
    """
    conversations = request.app.state.conversations
    api_business = _api_business(request, user)
    stages_on = bool(request.app.state.settings.customer_stages_enabled)
    ctx: dict = {
        "q": q,
        "selected_id": conversation_id,
        "selected": None,
        "messages": None,
        "stages_enabled": stages_on,
        "stage_saved": request.query_params.get("stage") == "saved",
        "guest_notice": GUEST_NOTICES.get(request.query_params.get("guest") or ""),
        "availability_enabled": bool(request.app.state.settings.availability_enabled),
        "availability_labels": AVAILABILITY_LABELS,
        "auto_replies": None,
        "auto_replies_notice": AUTO_REPLY_NOTICES.get(
            request.query_params.get("auto_replies") or ""
        ),
        "auto_reply_notice": AUTO_REPLY_NOTICES.get(request.query_params.get("auto_reply") or ""),
        "ai_history_notice": AI_HISTORY_NOTICES.get(request.query_params.get("ai_history") or ""),
        **extra,
    }
    if api_business is None:
        return _chats_render(request, not_connected=True, **ctx)
    ctx.update(_greeting_context(request, user))
    try:
        ctx["auto_replies"] = conversations.auto_replies(api_business)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("auto-reply switch unavailable")
    try:
        ctx["page"] = conversations.conversations(api_business, q=q or None, limit=CHATS_PAGE_SIZE)
    except ConversationsUnavailable:
        log.exception("conversations API unavailable")
        return _chats_render(request, 503, unavailable=True, **ctx)
    if conversation_id is None:
        return _chats_render(request, **ctx)
    try:
        ctx["selected"] = conversations.conversation(api_business, conversation_id)
        ctx["messages"] = conversations.messages(
            api_business, conversation_id, limit=MESSAGES_PAGE_SIZE
        )
    except ConversationNotFound:
        ctx["selected"] = ctx["messages"] = None
        return _chats_render(request, 404, not_found=True, **ctx)
    except ConversationsUnavailable:
        log.exception("conversations API unavailable conversation_id=%s", conversation_id)
        ctx["selected"] = ctx["messages"] = None
        return _chats_render(request, 503, chat_unavailable=True, **ctx)
    contact_id = (ctx["selected"].get("contact") or {}).get("id")
    if stages_on and contact_id:
        ctx.update(_stage_context(request, user, api_business, contact_id))
    if contact_id:
        ctx.update(guest_context(request, api_business, contact_id))  # WIZ-75
    if ctx["availability_enabled"] and contact_id:
        ctx.update(_availability_context(request, api_business, contact_id))
    return _chats_render(request, status_code, **ctx)


@router.post("/chats/{conversation_id}/auto-reply", response_class=HTMLResponse)
async def chat_auto_reply_submit(
    request: Request, conversation_id: str, user: AdminUser = Depends(current_user)
):
    """Pause or resume auto-replies for this chat (WIZ-40), then show it again."""
    api_business = _api_business(request, user)
    if api_business is None:
        return HTMLResponse("Not found.", status_code=404)
    form = await request.form()
    paused = str(form.get("paused") or "") == "1"
    try:
        request.app.state.conversations.set_auto_reply_paused(
            api_business, conversation_id, paused
        )
    except ConversationNotFound:
        return HTMLResponse("Conversation not found.", status_code=404)
    except ConversationsUnavailable:
        log.exception("auto-reply pause unavailable conversation_id=%s", conversation_id)
        return RedirectResponse(
            f"/chats/{conversation_id}?auto_reply=failed#details", status_code=303
        )
    notice = "paused" if paused else "resumed"
    return RedirectResponse(f"/chats/{conversation_id}?auto_reply={notice}#details", status_code=303)


@router.post("/chats/{conversation_id}/ai-history", response_class=HTMLResponse)
async def chat_ai_history_submit(
    request: Request, conversation_id: str, user: AdminUser = Depends(current_user)
):
    """Clear (cleared=1) or restore (cleared=0) the chat history the AI gets for this chat
    (WIZ-43), then show it again. Messages and the customer summary are kept."""
    api_business = _api_business(request, user)
    if api_business is None:
        return HTMLResponse("Not found.", status_code=404)
    form = await request.form()
    cleared = str(form.get("cleared") or "") == "1"
    try:
        request.app.state.conversations.set_ai_history_cleared(
            api_business, conversation_id, cleared, changed_by=str(user.id)
        )
    except ConversationNotFound:
        return HTMLResponse("Conversation not found.", status_code=404)
    except ConversationsUnavailable:
        log.exception("AI history change unavailable conversation_id=%s", conversation_id)
        return RedirectResponse(
            f"/chats/{conversation_id}?ai_history=failed#details", status_code=303
        )
    notice = "cleared" if cleared else "restored"
    return RedirectResponse(
        f"/chats/{conversation_id}?ai_history={notice}#details", status_code=303
    )


class StageFormError(ValueError):
    """A Stage form value the admin needs to fix."""


def parse_stage_form(form) -> dict:
    """{stage, check_in, check_out} from the Stage form, dates as ISO strings or None.

    Dates are kept only for the stages that use them (booked, staying, past); choosing
    Enquirer clears them. Raises StageFormError for an unknown stage, a bad date, or a
    check-out before the check-in.
    """
    stage = str(form.get("stage") or "").strip()
    if stage not in STAGES:
        raise StageFormError("Choose a stage.")
    dates: dict[str, str | None] = {}
    for name, label in (("check_in", "check-in"), ("check_out", "check-out")):
        raw = str(form.get(name) or "").strip()
        try:
            dates[name] = date.fromisoformat(raw).isoformat() if raw else None
        except ValueError as exc:
            raise StageFormError(f"Enter the {label} date as a date, like 2027-03-12.") from exc
    if stage not in DATED_STAGES:
        dates = {"check_in": None, "check_out": None}
    if dates["check_in"] and dates["check_out"] and dates["check_out"] < dates["check_in"]:
        raise StageFormError("Check-out can't be before check-in.")
    return {"stage": stage, **dates}


@router.post("/chats/{conversation_id}/stage", response_class=HTMLResponse)
async def chat_stage_submit(
    request: Request, conversation_id: str, user: AdminUser = Depends(current_user)
):
    """Save the Stage form, then show the chat again (or the form with its error)."""
    conversations = request.app.state.conversations
    api_business = _api_business(request, user)
    if api_business is None or not request.app.state.settings.customer_stages_enabled:
        return HTMLResponse("Not found.", status_code=404)
    form = await request.form()
    try:
        conversation = conversations.conversation(api_business, conversation_id)
    except ConversationNotFound:
        return HTMLResponse("Conversation not found.", status_code=404)
    except ConversationsUnavailable:
        log.exception("conversations API unavailable conversation_id=%s", conversation_id)
        return HTMLResponse("Chats are unavailable right now.", status_code=503)
    try:
        values = parse_stage_form(form)
    except StageFormError as e:
        kept = {k: str(form.get(k) or "") for k in ("stage", "check_in", "check_out")}
        return chats_view(
            request, user, conversation_id, "", status_code=422, stage_error=str(e),
            stage_form=kept,
        )
    try:
        conversations.set_stage(
            api_business, conversation["contact"]["id"], changed_by=user.id, **values
        )
    except ConversationNotFound:
        return HTMLResponse("Conversation not found.", status_code=404)
    except ConversationsUnavailable:
        log.exception("stage API unavailable conversation_id=%s", conversation_id)
        return chats_view(
            request, user, conversation_id, "", status_code=503,
            stage_error="The stage couldn't be saved. Try again in a minute.",
        )
    return RedirectResponse(f"/chats/{conversation_id}?stage=saved#details", status_code=303)


def _stage_context(request: Request, user: AdminUser, api_business: str, contact_id: str) -> dict:
    """The Stage section's data: the stage, its history and the admins who changed it."""
    conversations = request.app.state.conversations
    try:
        stage = conversations.stage(api_business, contact_id)
        events = conversations.stage_events(api_business, contact_id)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("stage API unavailable")
        return {"stage_unavailable": True}
    ids = {e.get("changed_by") for e in events} | {stage.get("changed_by")}
    ids.discard(None)
    admins: dict[str, str] = {}
    if ids:
        with request.app.state.session_factory() as db:
            rows = db.execute(
                select(AdminUser.id, AdminUser.email).where(
                    AdminUser.id.in_(ids), AdminUser.business_id == user.business_id
                )
            )
            admins = {row.id: row.email for row in rows}
    return {"stage": stage, "stage_events": events, "stage_admins": admins}


def _availability_context(request: Request, api_business: str, contact_id: str) -> dict:
    """The Availability section's data: the contact's last check (WIZ-47), or None."""
    try:
        check = request.app.state.conversations.availability_check(api_business, contact_id)
    except (ConversationNotFound, ConversationsUnavailable):
        log.exception("availability check API unavailable")
        return {"availability_unavailable": True}
    return {"availability_check": check}
