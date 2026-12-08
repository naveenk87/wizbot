"""Dashboard and health routes: GET / and GET /health.

Purpose:
    The signed-in landing page (business name, links to the pages this admin may open) and
    the unauthenticated health check used by the load balancer.

How it is used:
    main.create_app includes health_router and router (see routers.ROUTERS).

Contents:
    health_router: GET /health.
    router: GET / (dashboard).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from ..deps import current_user
from ..models import AdminUser
from ..templating import render
from .llm_log import may_view_llm_log
from .webhook_log import may_view_log

health_router = APIRouter()
router = APIRouter()


@health_router.get("/health")
def health():
    """Liveness check; public."""
    return {"status": "ok"}


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: AdminUser = Depends(current_user)):
    """The signed-in dashboard."""
    return render(
        request,
        "dashboard.html",
        business=user.business,
        can_view_webhook_log=may_view_log(request, user),
        can_view_llm_log=may_view_llm_log(request, user),
        availability_enabled=bool(request.app.state.settings.availability_enabled),
    )
