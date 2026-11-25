"""Webhook log routes (WIZ-24): the log pages and their JSON API.

Purpose:
    Lets allowed admins read every call WhatsApp made to the API's webhook, as HTML pages and
    as JSON, through app.state.webhook_log (a read-only wizbot_admin.webhook_log reader).

How it is used:
    main.create_app includes `router`. Only emails allowed by
    settings.can_view_webhook_log see it; others get 403.

Contents:
    may_view_log(request, user): whether this admin may see the webhook log.
    router: GET /webhook-log, /webhook-log/{event_id}, /api/webhook-events,
    /api/webhook-events/{event_id}.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..deps import current_user
from ..models import AdminUser
from ..templating import render
from ..webhook_log import EVENT_TYPES, SIGNATURE_RESULTS, WebhookLogUnavailable, parse_filters

log = logging.getLogger("wizbot_admin")

router = APIRouter()


def may_view_log(request: Request, user: AdminUser) -> bool:
    """Whether `user` may see the webhook log (see Settings.can_view_webhook_log)."""
    return request.app.state.settings.can_view_webhook_log(user.email)


def _unavailable_page(request: Request, filters):
    return render(
        request,
        "webhook_log.html",
        503,
        unavailable=True,
        filters=filters,
        event_types=EVENT_TYPES,
        signature_results=SIGNATURE_RESULTS,
    )


@router.get("/webhook-log", response_class=HTMLResponse)
def webhook_log_page(request: Request, user: AdminUser = Depends(current_user)):
    """One page of webhook calls, newest first, with filters."""
    if not may_view_log(request, user):
        return render(request, "webhook_log.html", 403, denied=True)
    filters = parse_filters(request.query_params)
    try:
        result = request.app.state.webhook_log.page(filters)
    except WebhookLogUnavailable:
        log.exception("webhook log unavailable")
        return _unavailable_page(request, filters)
    return render(
        request,
        "webhook_log.html",
        filters=filters,
        result=result,
        event_types=EVENT_TYPES,
        signature_results=SIGNATURE_RESULTS,
    )


@router.get("/webhook-log/{event_id}", response_class=HTMLResponse)
def webhook_event_page(request: Request, event_id: str, user: AdminUser = Depends(current_user)):
    """One webhook call in full."""
    if not may_view_log(request, user):
        return render(request, "webhook_log.html", 403, denied=True)
    try:
        event = request.app.state.webhook_log.get(event_id)
    except WebhookLogUnavailable:
        log.exception("webhook log unavailable")
        return _unavailable_page(request, parse_filters({}))
    if event is None:
        return render(request, "webhook_event.html", 404, event=None)
    # The list's filters ride along in the query string, so "Back" returns to the same page.
    back = parse_filters(request.query_params).query()
    return render(request, "webhook_event.html", event=event, back=back)


@router.get("/api/webhook-events")
def api_webhook_events(request: Request, user: AdminUser = Depends(current_user)):
    """JSON page of webhook calls; same filters as the page."""
    if not may_view_log(request, user):
        return JSONResponse({"detail": "Not allowed to view the webhook log."}, status_code=403)
    filters = parse_filters(request.query_params)
    if filters.errors:
        return JSONResponse({"detail": filters.errors}, status_code=422)
    try:
        return request.app.state.webhook_log.page(filters)
    except WebhookLogUnavailable:
        log.exception("webhook log unavailable")
        return JSONResponse({"detail": "The webhook log is unavailable."}, status_code=503)


@router.get("/api/webhook-events/{event_id}")
def api_webhook_event(request: Request, event_id: str, user: AdminUser = Depends(current_user)):
    """One webhook call in full, as JSON."""
    if not may_view_log(request, user):
        return JSONResponse({"detail": "Not allowed to view the webhook log."}, status_code=403)
    try:
        event = request.app.state.webhook_log.get(event_id)
    except WebhookLogUnavailable:
        log.exception("webhook log unavailable")
        return JSONResponse({"detail": "The webhook log is unavailable."}, status_code=503)
    if event is None:
        return JSONResponse({"detail": "No such webhook event."}, status_code=404)
    return event
