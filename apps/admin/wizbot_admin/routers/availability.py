"""Availability page (WIZ-47): the business's iCal feeds and a quick date check.

Purpose:
    Shows the room availability feeds services/api caches for this business (from
    AVAILABILITY_SOURCES there): each feed's unit, scope, last fetch status and error, how old
    its data is, and its next blocked nights; never the feed URL. "Fetch now" asks services/api
    to fetch the feeds straight away. "Check dates" runs the same free-room check auto-replies
    use (wizbot_admin.availability.check_stay) for typed dates, without the model, so an admin
    can compare it with MeruSync's Calendar View.

How it is used:
    main.create_app includes `router` (via ROUTERS). Handlers read app.state.conversations
    (the messaging API client) and app.state.settings. Hidden (404) when AVAILABILITY_ENABLED
    is false.

Contents:
    router: GET /availability, POST /availability/refresh.
"""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import availability as av
from ..conversations import ConversationNotFound, ConversationsUnavailable
from ..deps import current_user
from ..models import AdminUser
from ..templating import render

log = logging.getLogger("wizbot_admin.availability")

router = APIRouter()

NOTICES = {
    "fetched": "Fetched the feeds again.",
    "failed": "The feeds couldn't be fetched right now. Try again in a minute.",
}


def _api_business(request: Request, user: AdminUser) -> str | None:
    return request.app.state.settings.api_business_id_for(user.business_id)


def _enabled(request: Request) -> bool:
    return bool(request.app.state.settings.availability_enabled)


@router.get("/availability", response_class=HTMLResponse)
def availability_page(
    request: Request,
    check_in: str = "",
    check_out: str = "",
    user: AdminUser = Depends(current_user),
):
    """The feeds and, with ?check_in=&check_out=, which units are free for those dates."""
    if not _enabled(request):
        return HTMLResponse("Not found.", status_code=404)
    config = av.AvailabilityConfig.from_settings(request.app.state.settings)
    ctx: dict = {
        "snapshot": None,
        "check": None,
        "form": {"check_in": check_in, "check_out": check_out},
        "error": None,
        "notice": NOTICES.get(request.query_params.get("notice") or ""),
        "today": av.today_in(config.timezone).isoformat(),
    }
    api_business = _api_business(request, user)
    status_code = 200
    if api_business is None:
        ctx["not_connected"] = True
    else:
        try:
            ctx["snapshot"] = request.app.state.conversations.availability(api_business)
        except (ConversationNotFound, ConversationsUnavailable):
            log.exception("availability API unavailable")
            ctx["unavailable"] = True
            status_code = 503
    if check_in or check_out:
        try:
            start, end = av.parse_dates(check_in, check_out, config.max_nights)
        except av.DateError as exc:
            ctx["error"] = str(exc)
            status_code = 422
        else:
            if ctx["snapshot"] is not None:
                ctx["check"] = av.check_stay(ctx["snapshot"], start, end, source="test")
    return render(request, "availability.html", status_code, **ctx)


@router.post("/availability/refresh")
def availability_refresh(request: Request, user: AdminUser = Depends(current_user)):
    """Ask services/api to fetch the business's feeds now, then show the page again."""
    if not _enabled(request):
        return HTMLResponse("Not found.", status_code=404)
    api_business = _api_business(request, user)
    notice = "failed"
    if api_business is not None:
        try:
            request.app.state.conversations.refresh_availability(api_business)
            notice = "fetched"
        except (ConversationNotFound, ConversationsUnavailable):
            log.exception("availability refresh unavailable")
    return RedirectResponse(f"/availability?notice={notice}", status_code=303)
