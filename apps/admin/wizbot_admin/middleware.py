"""The auth guard: one middleware that protects every admin route except the public ones.

Purpose:
    Opens a database session per request, blocks cross-site form posts, resolves the signed-in
    user from the session cookie, and turns away anonymous requests: 401 for /api/..., and a
    redirect to /login?next=<page> for pages. New routes are guarded by default.

How it is used:
    main.create_app registers auth_guard with `app.middleware("http")`. It reads
    app.state.settings and app.state.session_factory, and sets request.state.db and
    request.state.user for deps.get_db and deps.current_user.

Contents:
    PUBLIC_PATHS, PUBLIC_PREFIXES: what is reachable without a session.
    UNSAFE_METHODS: methods that must pass the same-site check.
    is_public(path): whether `path` skips the session check.
    origin_ok(request): whether a request's Origin/Referer is this site (or absent).
    auth_guard(request, call_next): the middleware itself.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import auth

# Reachable without a session. Everything else, including routes added later, is guarded.
PUBLIC_PATHS = {
    "/health",
    "/login",
    "/signup",
    "/logout",
    "/api/auth/login",
    "/api/auth/signup",
    "/api/auth/logout",
    "/theme",
}
# /internal/ is services/api's (WIZ-40): those routes check their own bearer key instead.
PUBLIC_PREFIXES = ("/static/", "/internal/")
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def is_public(path: str) -> bool:
    """Whether `path` is reachable without a session."""
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def origin_ok(request: Request) -> bool:
    """Reject cross-site form posts.

    Requests without Origin/Referer (API clients) pass; browsers always send Origin on
    cross-site POSTs.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return True
    host = urlsplit(source).netloc
    return host == request.url.netloc or host == request.headers.get("host")


async def auth_guard(request: Request, call_next):
    """Open a DB session, check origin and session cookie, then run the route or turn it away."""
    settings = request.app.state.settings
    db = request.app.state.session_factory()
    request.state.db = db
    try:
        if request.method in UNSAFE_METHODS and not origin_ok(request):
            return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
        token = request.cookies.get(settings.session_cookie_name)
        user = auth.user_for_token(db, token, settings.effective_session_secret)
        request.state.user = user
        path = request.url.path
        if user is None and not is_public(path):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not authenticated."}, status_code=401)
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"/login?next={quote(path + query)}", status_code=303)
        return await call_next(request)
    finally:
        db.close()
