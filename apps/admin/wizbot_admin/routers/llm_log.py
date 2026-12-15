"""LLM call log routes (WIZ-41): the log pages and their JSON API.

Purpose:
    Lets allowed admins read every chat model call: what was sent (system prompt, history,
    <customer>, <stage>, chunks, question), the raw reply, tokens, latency, cost estimate and
    status, as HTML pages and as JSON, through app.state.llm_log (a wizbot_admin.llm_log
    LLMCallReader). It follows the webhook log pages (WIZ-24).

    Resend (WIZ-66): POST /llm-log/{id}/resend sends a call again with the current system
    prompt (wizbot_admin.llm_retry) and opens the new "retry" call; it only calls the model,
    never WhatsApp. POST /api/llm-calls/{id}/resend does the same and returns the new call.

How it is used:
    main.create_app includes `router`. Only emails allowed by settings.can_view_llm_log
    (LLM_LOG_ADMIN_EMAILS) see it; others get 403. Each admin sees their own business's calls
    plus calls with no business; settings.can_view_all_llm_calls (LLM_LOG_ALL_BUSINESSES_EMAILS)
    sees every business. A call from another business is a 404, on the page and the API.

Contents:
    may_view_llm_log(request, user): whether this admin may see the log.
    router: GET /llm-log, /llm-log/{call_id}, /api/llm-calls, /api/llm-calls/{call_id};
        POST /llm-log/{call_id}/resend, /api/llm-calls/{call_id}/resend.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..ai.call_log import SOURCES
from ..deps import current_user
from ..llm_log import STATUSES, parse_filters
from ..llm_retry import can_resend, resend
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
    return render(request, "llm_call.html", call=call, back=back, resend_blocked=can_resend(call))


@router.post("/llm-log/{call_id}/resend", response_class=HTMLResponse)
def llm_call_resend(request: Request, call_id: str, user: AdminUser = Depends(current_user)):
    """Resend a call with the current system prompt (WIZ-66), then open the new call.

    Runs in FastAPI's thread pool (a plain def), since the model call blocks until it answers
    or the answer timeout passes. A timeout or model error still opens the new call, which
    shows it. Only when nothing was logged does this page show the error itself.
    """
    if not may_view_llm_log(request, user):
        return render(request, "llm_log.html", 403, denied=True)
    reader = request.app.state.llm_log
    call = reader.get(call_id, _scope(request, user))
    if call is None:
        return render(request, "llm_call.html", 404, call=None)
    result = resend(request.app, call, user.id)
    if result.call_id and reader.get(result.call_id, _scope(request, user)) is not None:
        return RedirectResponse(f"/llm-log/{result.call_id}", status_code=303)
    error = result.error or "The resend wasn't logged (LLM_CALL_LOG_ENABLED is off)."
    return render(
        request,
        "llm_call.html",
        409 if result.status == "unavailable" else 200,
        call=call,
        back={},
        resend_blocked=can_resend(call),
        resend_error=error,
        resend_reply=result.reply,
    )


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


@router.post("/api/llm-calls/{call_id}/resend")
def api_llm_call_resend(request: Request, call_id: str, user: AdminUser = Depends(current_user)):
    """Resend a call with the current system prompt (WIZ-66); returns the new call as JSON."""
    if not may_view_llm_log(request, user):
        return JSONResponse({"detail": DENIED}, status_code=403)
    reader = request.app.state.llm_log
    scope = _scope(request, user)
    call = reader.get(call_id, scope)
    if call is None:
        return JSONResponse({"detail": "No such LLM call."}, status_code=404)
    result = resend(request.app, call, user.id)
    new = reader.get(result.call_id, scope) if result.call_id else None
    if new is None:
        status = 409 if result.status == "unavailable" else 502
        detail = result.error or "The resend wasn't logged (LLM_CALL_LOG_ENABLED is off)."
        return JSONResponse({"detail": detail, "reply": result.reply}, status_code=status)
    return new
