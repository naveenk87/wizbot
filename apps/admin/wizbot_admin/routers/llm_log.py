"""LLM call log routes (WIZ-41): the log pages and their JSON API.

Purpose:
    Lets allowed admins read every chat model call: what was sent (system prompt, history,
    <customer>, <stage>, chunks, question), the raw reply, tokens, latency, cost estimate and
    status, as HTML pages and as JSON, through app.state.llm_log (a wizbot_admin.llm_log
    LLMCallReader). It follows the webhook log pages (WIZ-24).

How it is used:
    main.create_app includes `router`. Only emails allowed by settings.can_view_llm_log
    (LLM_LOG_ADMIN_EMAILS) see it; others get 403. Each admin sees their own business's calls
    plus calls with no business; settings.can_view_all_llm_calls (LLM_LOG_ALL_BUSINESSES_EMAILS)
    sees every business. A call from another business is a 404, on the page and the API.

Contents:
    may_view_llm_log(request, user): whether this admin may see the log.
    router: GET /llm-log, /llm-log/{call_id}, /api/llm-calls, /api/llm-calls/{call_id}.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..ai.call_log import SOURCES
from ..deps import current_user
from ..llm_log import STATUSES, parse_filters
from ..models import AdminUser
from ..templating import render

router = APIRouter()

DENIED = "Not allowed to view the LLM call log."


def may_view_llm_log(request: Request, user: AdminUser) -> bool:
    """Whether `user` may see the LLM call log (see Settings.can_view_llm_log)."""
    return request.app.state.settings.can_view_llm_log(user.email)


def _scope(request: Request, user: AdminUser) -> str | None:
    """The business whose calls this admin sees, or None for an operator who sees all."""
    if request.app.state.settings.can_view_all_llm_calls(user.email):
        return None
    return user.business_id


@router.get("/llm-log", response_class=HTMLResponse)
def llm_log_page(request: Request, user: AdminUser = Depends(current_user)):
    """One page of model calls, newest first, with filters and totals."""
    if not may_view_llm_log(request, user):
        return render(request, "llm_log.html", 403, denied=True)
    scope = _scope(request, user)
    filters = parse_filters(request.query_params)
    reader = request.app.state.llm_log
    settings = request.app.state.settings
    return render(
        request,
        "llm_log.html",
        filters=filters,
        result=reader.page(filters, scope),
        sources=SOURCES,
        statuses=STATUSES,
        businesses=reader.businesses() if scope is None else [],
        operator=scope is None,
        retention_days=settings.llm_call_log_retention_days,
        enabled=settings.llm_call_log_enabled,
        store_text=settings.llm_call_log_store_text,
    )


@router.get("/llm-log/{call_id}", response_class=HTMLResponse)
def llm_call_page(request: Request, call_id: str, user: AdminUser = Depends(current_user)):
    """One model call in full."""
    if not may_view_llm_log(request, user):
        return render(request, "llm_log.html", 403, denied=True)
    call = request.app.state.llm_log.get(call_id, _scope(request, user))
    if call is None:
        return render(request, "llm_call.html", 404, call=None)
    # The list's filters ride along in the query string, so "Back" returns to the same page.
    back = parse_filters(request.query_params).query()
    return render(request, "llm_call.html", call=call, back=back)


@router.get("/api/llm-calls")
def api_llm_calls(request: Request, user: AdminUser = Depends(current_user)):
    """JSON page of model calls with totals; same filters as the page."""
    if not may_view_llm_log(request, user):
        return JSONResponse({"detail": DENIED}, status_code=403)
    filters = parse_filters(request.query_params)
    if filters.errors:
        return JSONResponse({"detail": filters.errors}, status_code=422)
    return request.app.state.llm_log.page(filters, _scope(request, user))


@router.get("/api/llm-calls/{call_id}")
def api_llm_call(request: Request, call_id: str, user: AdminUser = Depends(current_user)):
    """One model call in full, as JSON."""
    if not may_view_llm_log(request, user):
        return JSONResponse({"detail": DENIED}, status_code=403)
    call = request.app.state.llm_log.get(call_id, _scope(request, user))
    if call is None:
        return JSONResponse({"detail": "No such LLM call."}, status_code=404)
    return call
