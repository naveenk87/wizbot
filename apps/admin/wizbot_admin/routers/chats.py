"""Chats page routes (WIZ-27): the three-panel page, its scroll fragments, and media.

Purpose:
    Shows a business's WhatsApp users, one user's messages and their contact details. All data
    comes from the messaging API (WIZ-11) through app.state.conversations, scoped to the API
    business that settings.api_business_id_for maps the admin's business to.

How it is used:
    main.create_app includes `router`. /chats/_rows and /chats/media/{media_id} are declared
    before /chats/{conversation_id} so they match first; keep that order.

Contents:
    CHATS_PAGE_SIZE, MESSAGES_PAGE_SIZE: how many users and messages one page loads.
    router: GET /chats, /chats/_rows, /chats/media/{media_id}, /chats/{conversation_id},
    /chats/{conversation_id}/_older.
    chats_view(request, user, conversation_id, q): build the full three-panel page.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask

from ..conversations import ConversationNotFound, ConversationsUnavailable, MediaNotReady
from ..deps import current_user
from ..models import AdminUser
from ..templating import render

log = logging.getLogger("wizbot_admin")

router = APIRouter()

CHATS_PAGE_SIZE = 30
MESSAGES_PAGE_SIZE = 50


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


def chats_view(request: Request, user: AdminUser, conversation_id: str | None, q: str):
    """The three-panel page: users list, the selected user's messages, and their details."""
    conversations = request.app.state.conversations
    api_business = _api_business(request, user)
    ctx: dict = {"q": q, "selected_id": conversation_id, "selected": None, "messages": None}
    if api_business is None:
        return _chats_render(request, not_connected=True, **ctx)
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
    return _chats_render(request, **ctx)
