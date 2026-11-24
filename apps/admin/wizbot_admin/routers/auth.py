"""Sign-up, log-in and log-out: the HTML pages and the JSON API.

Purpose:
    The routes a business uses to create its account and sign in or out, as server-rendered
    forms (/login, /signup, /logout) and as JSON (/api/auth/*, /api/me). Both share the rate
    limits and cookie rules in sessions.py and the domain rules in wizbot_admin/auth.py.

How it is used:
    main.create_app includes pages_router and api_router (see routers.ROUTERS). All of these
    paths except /api/me are in middleware.PUBLIC_PATHS.

Contents:
    SignupBody, LoginBody: JSON bodies of the sign-up and log-in API.
    pages_router: GET/POST /login, GET/POST /signup, POST /logout.
    api_router: POST /api/auth/signup, /api/auth/login, /api/auth/logout, GET /api/me.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import auth
from ..deps import current_user, get_db
from ..models import AdminUser
from ..sessions import (
    TOO_MANY_ATTEMPTS,
    check_rate_limit,
    clear_session_cookie,
    client_ip,
    do_login,
    ip_limit,
    start_session,
)
from ..templating import render

log = logging.getLogger("wizbot_admin")

pages_router = APIRouter()
api_router = APIRouter()


class SignupBody(BaseModel):
    """JSON body of POST /api/auth/signup."""

    business_name: str
    email: str
    password: str


class LoginBody(BaseModel):
    """JSON body of POST /api/auth/login."""

    email: str
    password: str


def _safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects after log-in."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def _user_json(user: AdminUser) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "business": {"id": user.business.id, "name": user.business.name},
    }


def _end_session(request: Request, db: Session) -> None:
    settings = request.app.state.settings
    auth.end_session(
        db, request.cookies.get(settings.session_cookie_name), settings.effective_session_secret
    )


# ----- Pages -----


@pages_router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    """The sign-in form; a signed-in user goes straight to `next`."""
    if request.state.user:
        return RedirectResponse(_safe_next(next), status_code=303)
    return render(request, "login.html", next=_safe_next(next), email="")


@pages_router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    """Sign in from the form, then redirect to `next` with a session cookie."""
    nxt = _safe_next(next)
    wait = check_rate_limit(request, email)
    if wait is not None:
        resp = render(request, "login.html", 429, error=TOO_MANY_ATTEMPTS, next=nxt, email=email)
        resp.headers["Retry-After"] = str(int(wait))
        return resp
    try:
        user = do_login(request, db, email, password)
    except auth.AuthError as exc:
        log.info("login failed ip=%s", client_ip(request))
        return render(
            request, "login.html", exc.status_code, error=exc.message, next=nxt, email=email
        )
    response = RedirectResponse(nxt, status_code=303)
    start_session(request, response, db, user)
    return response


@pages_router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    """The sign-up form; a signed-in user goes to the dashboard."""
    if request.state.user:
        return RedirectResponse("/", status_code=303)
    return render(request, "signup.html", business_name="", email="")


@pages_router.post("/signup", response_class=HTMLResponse)
def signup_submit(
    request: Request,
    business_name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    """Create the business and its owner from the form, then sign in."""
    wait = ip_limit(request)
    if wait is not None:
        resp = render(
            request,
            "signup.html",
            429,
            error=TOO_MANY_ATTEMPTS,
            business_name=business_name,
            email=email,
        )
        resp.headers["Retry-After"] = str(int(wait))
        return resp
    try:
        user = auth.sign_up(db, auth.SignupData(business_name, email, password))
    except auth.AuthError as exc:
        return render(
            request,
            "signup.html",
            exc.status_code,
            error=exc.message,
            business_name=business_name,
            email=email,
        )
    log.info("signup succeeded user_id=%s business_id=%s", user.id, user.business_id)
    response = RedirectResponse("/", status_code=303)
    start_session(request, response, db, user)
    return response


@pages_router.post("/logout")
def logout_submit(request: Request, db: Session = Depends(get_db)):
    """End the session and go back to the sign-in page."""
    _end_session(request, db)
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response, request.app.state.settings)
    return response


# ----- JSON API -----


def _too_many(wait: float) -> JSONResponse:
    return JSONResponse(
        {"detail": TOO_MANY_ATTEMPTS}, status_code=429, headers={"Retry-After": str(int(wait))}
    )


@api_router.post("/api/auth/signup", status_code=201)
def api_signup(body: SignupBody, request: Request, db: Session = Depends(get_db)):
    """JSON sign-up: 201 with the user and business, and a session cookie."""
    wait = ip_limit(request)
    if wait is not None:
        return _too_many(wait)
    try:
        user = auth.sign_up(db, auth.SignupData(body.business_name, body.email, body.password))
    except auth.AuthError as exc:
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)
    log.info("signup succeeded user_id=%s business_id=%s", user.id, user.business_id)
    response = JSONResponse(_user_json(user), status_code=201)
    start_session(request, response, db, user)
    return response


@api_router.post("/api/auth/login")
def api_login(body: LoginBody, request: Request, db: Session = Depends(get_db)):
    """JSON log-in: the user and business, and a session cookie."""
    wait = check_rate_limit(request, body.email)
    if wait is not None:
        return _too_many(wait)
    try:
        user = do_login(request, db, body.email, body.password)
    except auth.AuthError as exc:
        log.info("login failed ip=%s", client_ip(request))
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)
    response = JSONResponse(_user_json(user))
    start_session(request, response, db, user)
    return response


@api_router.post("/api/auth/logout", status_code=204)
def api_logout(request: Request, db: Session = Depends(get_db)):
    """JSON log-out: 204 and the cookie cleared."""
    _end_session(request, db)
    response = Response(status_code=204)
    clear_session_cookie(response, request.app.state.settings)
    return response


@api_router.get("/api/me")
def api_me(user: AdminUser = Depends(current_user)):
    """The signed-in user and their business."""
    return _user_json(user)
