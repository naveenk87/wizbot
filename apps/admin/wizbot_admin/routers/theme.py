"""Theme fallback route: POST /theme (WIZ-31).

Purpose:
    Lets the theme toggle work without JavaScript. The toggle is a small form; with
    JavaScript on, static/theme.js handles it in the page and this route is never called.

How it is used:
    main.create_app includes `router` (see routers.ROUTERS). The path is public (see
    middleware.PUBLIC_PATHS) because the toggle is on the login and signup pages too.

Contents:
    router: POST /theme (theme_submit).
"""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from ..theme import THEME_COOKIE, THEME_MAX_AGE, THEMES
from .auth import _safe_next

router = APIRouter()


@router.post("/theme")
def theme_submit(request: Request, theme: str = Form("system"), next: str = Form("/")):
    """Save the chosen theme in its cookie, then go back to the local page `next`."""
    response = RedirectResponse(_safe_next(next), status_code=303)
    response.set_cookie(
        THEME_COOKIE,
        theme if theme in THEMES else "system",
        max_age=THEME_MAX_AGE,
        secure=request.app.state.settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )
    return response
