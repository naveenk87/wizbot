"""Session cookies, log-in rate limits and the log-in step shared by the auth pages and API.

Purpose:
    Keeps the cookie flags, the two rate limiters (per IP, and per email+IP) and the
    "authenticate then reset the account limiter" step in one place, so the HTML forms and the
    JSON API behave the same. The domain rules (hashing, session rows) stay in auth.py.

How it is used:
    routers/auth.py calls check_rate_limit / ip_limit before trying a log-in or sign-up,
    do_login to authenticate, and start_session / clear_session_cookie on the response.
    Settings and limiters are read from request.app.state.

Contents:
    TOO_MANY_ATTEMPTS: the message shown when a rate limit is hit.
    set_session_cookie(response, settings, token), clear_session_cookie(response, settings).
    start_session(request, response, db, user): create a session row and set its cookie.
    client_ip(request): the caller's IP, or "unknown".
    ip_limit(request): count one attempt against the per-IP limiter.
    check_rate_limit(request, email): count one log-in attempt against both limiters.
    do_login(request, db, email, password): authenticate and reset the account limiter.
"""

from __future__ import annotations

import logging

from fastapi import Request, Response
from sqlalchemy.orm import Session

from . import auth
from .config import Settings
from .models import AdminUser

log = logging.getLogger("wizbot_admin")

TOO_MANY_ATTEMPTS = "Too many sign-in attempts. Try again in a few minutes."


def set_session_cookie(response: Response, settings: Settings, token: str) -> None:
    """Set the HttpOnly, SameSite=Lax session cookie carrying `token`."""
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    """Delete the session cookie with the same flags it was set with."""
    response.delete_cookie(
        settings.session_cookie_name,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


def start_session(request: Request, response: Response, db: Session, user: AdminUser) -> None:
    """Create a server-side session for `user` and set its cookie on `response`."""
    settings: Settings = request.app.state.settings
    token = auth.create_session(
        db, user, settings.effective_session_secret, settings.session_ttl_hours
    )
    set_session_cookie(response, settings, token)


def client_ip(request: Request) -> str:
    """The caller's IP address, or "unknown" when the server does not know it."""
    return request.client.host if request.client else "unknown"


def ip_limit(request: Request) -> float | None:
    """Count one attempt for this IP; seconds to wait when over the limit, else None."""
    return request.app.state.ip_limiter.hit(client_ip(request))


def check_rate_limit(request: Request, email: str) -> float | None:
    """Count one log-in attempt per IP and per email+IP; seconds to wait, or None."""
    ip = client_ip(request)
    wait = request.app.state.ip_limiter.hit(ip)
    if wait is None:
        wait = request.app.state.account_limiter.hit(f"{ip}|{auth.normalize_email(email)}")
    if wait is not None:
        log.warning("login rate limit hit ip=%s", ip)
    return wait


def do_login(request: Request, db: Session, email: str, password: str) -> AdminUser:
    """Authenticate, then reset this email+IP's limiter. Raises auth.AuthError on failure."""
    user = auth.authenticate(db, email, password)
    request.app.state.account_limiter.reset(f"{client_ip(request)}|{auth.normalize_email(email)}")
    log.info("login succeeded user_id=%s", user.id)
    return user
