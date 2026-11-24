"""WizBot admin app: server-rendered pages plus a small JSON API, all behind one auth guard.

Purpose:
    The FastAPI app where a business signs up, signs in, reads its WhatsApp chats, reads the
    log of WhatsApp webhook calls, and (later) manages WhatsApp and its knowledge base. One middleware guards every route except PUBLIC_PATHS, blocks cross-site
    form posts, and opens a database session per request.

How it is used:
    Run with `uvicorn wizbot_admin.main:app` (see apps/admin/README.md and the Dockerfile);
    `app` is built lazily on first access. Tests call create_app(settings) directly, passing
    `conversations=` to swap the messaging API client for one on a mock transport.

Contents:
    create_app(settings, conversations): build the app; its routes are /health, /login,
    /signup, /logout, / (dashboard), /chats, /chats/{conversation_id}, /chats/_rows,
    /chats/{conversation_id}/_older and /chats/media/{media_id} (WIZ-27),
    /webhook-log and /webhook-log/{id} (WIZ-24), /api/auth/signup,
    /api/auth/login, /api/auth/logout, /api/me, /api/webhook-events and
    /api/webhook-events/{id}.
    SignupBody, LoginBody: JSON bodies of the sign-up and log-in API.
    PUBLIC_PATHS, PUBLIC_PREFIXES: what is reachable without a session.
    app: the module-level app, created from the environment on first access.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.background import BackgroundTask

from . import auth, chats
from .config import Settings
from .conversations import (
    ConversationNotFound,
    ConversationsClient,
    ConversationsUnavailable,
    MediaNotReady,
)
from .models import AdminUser, Base
from .security import RateLimiter
from .webhook_log import (
    EVENT_TYPES,
    SIGNATURE_RESULTS,
    WebhookLogReader,
    WebhookLogUnavailable,
    parse_filters,
    pretty_json,
)

log = logging.getLogger("wizbot_admin")

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["pretty_json"] = pretty_json
for _name in ("display_name", "initial", "type_label", "preview", "status_label", "short_time",
              "list_time", "iso", "format_number"):
    templates.env.filters[_name] = getattr(chats, _name)

# Reachable without a session. Everything else, including routes added later, is guarded.
PUBLIC_PATHS = {
    "/health",
    "/login",
    "/signup",
    "/logout",
    "/api/auth/login",
    "/api/auth/signup",
    "/api/auth/logout",
}
PUBLIC_PREFIXES = ("/static/",)
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
TOO_MANY_ATTEMPTS = "Too many sign-in attempts. Try again in a few minutes."


class SignupBody(BaseModel):
    """JSON body of POST /api/auth/signup."""

    business_name: str
    email: str
    password: str


class LoginBody(BaseModel):
    """JSON body of POST /api/auth/login."""

    email: str
    password: str


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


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


def _make_engine(url: str):
    """A sync engine; SQLite in memory shares one connection so tests see one database."""
    engine_kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        engine_kwargs = {"connect_args": {"check_same_thread": False}}
        if url in {"sqlite://", "sqlite:///:memory:"}:
            engine_kwargs["poolclass"] = StaticPool
    return create_engine(url, **engine_kwargs)


def create_app(
    settings: Settings | None = None, conversations: ConversationsClient | None = None
) -> FastAPI:
    """Build the admin app: database, rate limiters, auth guard, pages and JSON API."""
    settings = settings or Settings.from_env()
    settings.validate()
    secret = settings.effective_session_secret

    engine = _make_engine(settings.database_url)
    # Schema is created on start-up for now; switch to Alembic migrations with the shared DB setup (WIZ-8).
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    # The webhook call log lives in the API's database, which is usually this one too.
    log_url = settings.effective_webhook_log_database_url
    log_engine = engine if log_url == settings.database_url else _make_engine(log_url)
    webhook_log = WebhookLogReader(log_engine)

    # Per email+IP (stops guessing one account) and per IP (stops spraying many accounts).
    account_limiter = RateLimiter(
        settings.login_rate_limit_attempts, settings.login_rate_limit_window_seconds
    )
    ip_limiter = RateLimiter(
        settings.login_rate_limit_ip_attempts, settings.login_rate_limit_window_seconds
    )

    # Contacts, conversations and messages come from the messaging API (WIZ-11), never its tables.
    conversations = conversations or ConversationsClient(
        settings.api_base_url, settings.api_service_key
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        conversations.close()

    app = FastAPI(
        title="WizBot admin", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.settings = settings
    app.state.conversations = conversations
    app.state.engine = engine
    app.state.webhook_log = webhook_log
    app.state.account_limiter = account_limiter
    app.state.ip_limiter = ip_limiter
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    def _origin_ok(request: Request) -> bool:
        """Reject cross-site form posts. Requests without Origin/Referer (API clients) pass;
        browsers always send Origin on cross-site POSTs."""
        source = request.headers.get("origin") or request.headers.get("referer")
        if not source:
            return True
        host = urlsplit(source).netloc
        return host == request.url.netloc or host == request.headers.get("host")

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        db = SessionLocal()
        request.state.db = db
        try:
            if request.method in UNSAFE_METHODS and not _origin_ok(request):
                return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
            token = request.cookies.get(settings.session_cookie_name)
            user = auth.user_for_token(db, token, secret)
            request.state.user = user
            path = request.url.path
            if user is None and not _is_public(path):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Not authenticated."}, status_code=401)
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(f"/login?next={quote(path + query)}", status_code=303)
            return await call_next(request)
        finally:
            db.close()

    def get_db(request: Request) -> Session:
        return request.state.db

    def current_user(request: Request) -> AdminUser:
        return request.state.user

    def set_session_cookie(response: Response, token: str) -> None:
        response.set_cookie(
            settings.session_cookie_name,
            token,
            max_age=settings.session_ttl_hours * 3600,
            httponly=True,
            secure=settings.session_cookie_secure,
            samesite="lax",
            path="/",
        )

    def clear_session_cookie(response: Response) -> None:
        response.delete_cookie(
            settings.session_cookie_name,
            httponly=True,
            secure=settings.session_cookie_secure,
            samesite="lax",
            path="/",
        )

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def check_rate_limit(request: Request, email: str) -> float | None:
        ip = client_ip(request)
        wait = ip_limiter.hit(ip)
        if wait is None:
            wait = account_limiter.hit(f"{ip}|{auth.normalize_email(email)}")
        if wait is not None:
            log.warning("login rate limit hit ip=%s", ip)
        return wait

    def do_login(request: Request, db: Session, email: str, password: str) -> AdminUser:
        user = auth.authenticate(db, email, password)
        account_limiter.reset(f"{client_ip(request)}|{auth.normalize_email(email)}")
        log.info("login succeeded user_id=%s", user.id)
        return user

    # ----- Health -----

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # ----- Pages -----

    def render(request: Request, name: str, status_code: int = 200, **context):
        return templates.TemplateResponse(
            request, name, {"user": request.state.user, **context}, status_code=status_code
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        if request.state.user:
            return RedirectResponse(_safe_next(next), status_code=303)
        return render(request, "login.html", next=_safe_next(next), email="")

    @app.post("/login", response_class=HTMLResponse)
    def login_submit(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        next: str = Form("/"),
        db: Session = Depends(get_db),
    ):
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
            return render(request, "login.html", exc.status_code, error=exc.message, next=nxt, email=email)
        response = RedirectResponse(nxt, status_code=303)
        set_session_cookie(response, auth.create_session(db, user, secret, settings.session_ttl_hours))
        return response

    @app.get("/signup", response_class=HTMLResponse)
    def signup_page(request: Request):
        if request.state.user:
            return RedirectResponse("/", status_code=303)
        return render(request, "signup.html", business_name="", email="")

    @app.post("/signup", response_class=HTMLResponse)
    def signup_submit(
        request: Request,
        business_name: str = Form(""),
        email: str = Form(""),
        password: str = Form(""),
        db: Session = Depends(get_db),
    ):
        wait = ip_limiter.hit(client_ip(request))
        if wait is not None:
            resp = render(
                request, "signup.html", 429, error=TOO_MANY_ATTEMPTS, business_name=business_name, email=email
            )
            resp.headers["Retry-After"] = str(int(wait))
            return resp
        try:
            user = auth.sign_up(db, auth.SignupData(business_name, email, password))
        except auth.AuthError as exc:
            return render(
                request, "signup.html", exc.status_code, error=exc.message, business_name=business_name, email=email
            )
        log.info("signup succeeded user_id=%s business_id=%s", user.id, user.business_id)
        response = RedirectResponse("/", status_code=303)
        set_session_cookie(response, auth.create_session(db, user, secret, settings.session_ttl_hours))
        return response

    @app.post("/logout")
    def logout_submit(request: Request, db: Session = Depends(get_db)):
        auth.end_session(db, request.cookies.get(settings.session_cookie_name), secret)
        response = RedirectResponse("/login", status_code=303)
        clear_session_cookie(response)
        return response

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, user: AdminUser = Depends(current_user)):
        return render(
            request,
            "dashboard.html",
            business=user.business,
            can_view_webhook_log=may_view_log(user),
        )

    # ----- Chats (WIZ-27) -----

    CHATS_PAGE_SIZE = 30
    MESSAGES_PAGE_SIZE = 50

    def chats_render(request: Request, status_code: int = 200, **context):
        return render(request, "chats/page.html", status_code, **context)

    @app.get("/chats", response_class=HTMLResponse)
    def chats_page(request: Request, q: str = "", user: AdminUser = Depends(current_user)):
        return chats_view(request, user, None, q.strip())

    @app.get("/chats/_rows", response_class=HTMLResponse)
    def chats_rows(
        request: Request, cursor: str = "", q: str = "", selected: str = "",
        user: AdminUser = Depends(current_user),
    ):
        """The next page of the users list, as HTML rows for the page's script to append."""
        api_business = settings.api_business_id_for(user.business_id)
        if api_business is None:
            return HTMLResponse("", status_code=404)
        try:
            page = conversations.conversations(
                api_business, cursor=cursor or None, q=q.strip() or None, limit=CHATS_PAGE_SIZE
            )
        except ConversationsUnavailable:
            log.exception("conversations API unavailable")
            return HTMLResponse("", status_code=503)
        resp = render(request, "chats/_rows.html", page=page, q=q.strip(), selected_id=selected)
        resp.headers["X-Chats-Fragment"] = "rows"
        return resp

    @app.get("/chats/media/{media_id}")
    def chats_media(media_id: str, user: AdminUser = Depends(current_user)):
        """Open a message's media: redirect to its signed URL, or stream it from the API."""
        api_business = settings.api_business_id_for(user.business_id)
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
            media_type=upstream.headers.get("content-type") or media.get("mime_type")
            or "application/octet-stream",
            headers=headers,
            background=BackgroundTask(upstream.close),
        )

    @app.get("/chats/{conversation_id}", response_class=HTMLResponse)
    def chat_page(
        request: Request, conversation_id: str, q: str = "",
        user: AdminUser = Depends(current_user),
    ):
        return chats_view(request, user, conversation_id, q.strip())

    @app.get("/chats/{conversation_id}/_older", response_class=HTMLResponse)
    def chat_older(
        request: Request, conversation_id: str, cursor: str = "",
        user: AdminUser = Depends(current_user),
    ):
        """The page of messages before `cursor`, as HTML for the page's script to prepend."""
        api_business = settings.api_business_id_for(user.business_id)
        if api_business is None or not cursor:
            return HTMLResponse("", status_code=404)
        try:
            page = conversations.messages(
                api_business, conversation_id, cursor=cursor, limit=MESSAGES_PAGE_SIZE
            )
        except ConversationNotFound:
            return HTMLResponse("", status_code=404)
        except ConversationsUnavailable:
            log.exception("conversations API unavailable")
            return HTMLResponse("", status_code=503)
        resp = render(
            request, "chats/_messages.html", messages=page, conversation_id=conversation_id
        )
        resp.headers["X-Chats-Fragment"] = "messages"
        return resp

    def chats_view(request: Request, user: AdminUser, conversation_id: str | None, q: str):
        """The three-panel page: users list, the selected user's messages, and their details."""
        api_business = settings.api_business_id_for(user.business_id)
        ctx: dict = {"q": q, "selected_id": conversation_id, "selected": None, "messages": None}
        if api_business is None:
            return chats_render(request, not_connected=True, **ctx)
        try:
            ctx["page"] = conversations.conversations(api_business, q=q or None, limit=CHATS_PAGE_SIZE)
        except ConversationsUnavailable:
            log.exception("conversations API unavailable")
            return chats_render(request, 503, unavailable=True, **ctx)
        if conversation_id is None:
            return chats_render(request, **ctx)
        try:
            ctx["selected"] = conversations.conversation(api_business, conversation_id)
            ctx["messages"] = conversations.messages(
                api_business, conversation_id, limit=MESSAGES_PAGE_SIZE
            )
        except ConversationNotFound:
            ctx["selected"] = ctx["messages"] = None
            return chats_render(request, 404, not_found=True, **ctx)
        except ConversationsUnavailable:
            log.exception("conversations API unavailable conversation_id=%s", conversation_id)
            ctx["selected"] = ctx["messages"] = None
            return chats_render(request, 503, chat_unavailable=True, **ctx)
        return chats_render(request, **ctx)

    # ----- Webhook log (WIZ-24) -----

    def may_view_log(user: AdminUser) -> bool:
        return settings.can_view_webhook_log(user.email)

    @app.get("/webhook-log", response_class=HTMLResponse)
    def webhook_log_page(request: Request, user: AdminUser = Depends(current_user)):
        if not may_view_log(user):
            return render(request, "webhook_log.html", 403, denied=True)
        filters = parse_filters(request.query_params)
        try:
            result = webhook_log.page(filters)
        except WebhookLogUnavailable:
            log.exception("webhook log unavailable")
            return render(request, "webhook_log.html", 503, unavailable=True, filters=filters,
                          event_types=EVENT_TYPES, signature_results=SIGNATURE_RESULTS)
        return render(
            request,
            "webhook_log.html",
            filters=filters,
            result=result,
            event_types=EVENT_TYPES,
            signature_results=SIGNATURE_RESULTS,
        )

    @app.get("/webhook-log/{event_id}", response_class=HTMLResponse)
    def webhook_event_page(request: Request, event_id: str, user: AdminUser = Depends(current_user)):
        if not may_view_log(user):
            return render(request, "webhook_log.html", 403, denied=True)
        try:
            event = webhook_log.get(event_id)
        except WebhookLogUnavailable:
            log.exception("webhook log unavailable")
            return render(request, "webhook_log.html", 503, unavailable=True, filters=parse_filters({}),
                          event_types=EVENT_TYPES, signature_results=SIGNATURE_RESULTS)
        if event is None:
            return render(request, "webhook_event.html", 404, event=None)
        # The list's filters ride along in the query string, so "Back" returns to the same page.
        back = parse_filters(request.query_params).query()
        return render(request, "webhook_event.html", event=event, back=back)

    @app.get("/api/webhook-events")
    def api_webhook_events(request: Request, user: AdminUser = Depends(current_user)):
        if not may_view_log(user):
            return JSONResponse({"detail": "Not allowed to view the webhook log."}, status_code=403)
        filters = parse_filters(request.query_params)
        if filters.errors:
            return JSONResponse({"detail": filters.errors}, status_code=422)
        try:
            return webhook_log.page(filters)
        except WebhookLogUnavailable:
            log.exception("webhook log unavailable")
            return JSONResponse({"detail": "The webhook log is unavailable."}, status_code=503)

    @app.get("/api/webhook-events/{event_id}")
    def api_webhook_event(event_id: str, user: AdminUser = Depends(current_user)):
        if not may_view_log(user):
            return JSONResponse({"detail": "Not allowed to view the webhook log."}, status_code=403)
        try:
            event = webhook_log.get(event_id)
        except WebhookLogUnavailable:
            log.exception("webhook log unavailable")
            return JSONResponse({"detail": "The webhook log is unavailable."}, status_code=503)
        if event is None:
            return JSONResponse({"detail": "No such webhook event."}, status_code=404)
        return event

    # ----- JSON API -----

    @app.post("/api/auth/signup", status_code=201)
    def api_signup(body: SignupBody, request: Request, db: Session = Depends(get_db)):
        wait = ip_limiter.hit(client_ip(request))
        if wait is not None:
            return JSONResponse(
                {"detail": TOO_MANY_ATTEMPTS}, status_code=429, headers={"Retry-After": str(int(wait))}
            )
        try:
            user = auth.sign_up(db, auth.SignupData(body.business_name, body.email, body.password))
        except auth.AuthError as exc:
            return JSONResponse({"detail": exc.message}, status_code=exc.status_code)
        log.info("signup succeeded user_id=%s business_id=%s", user.id, user.business_id)
        response = JSONResponse(_user_json(user), status_code=201)
        set_session_cookie(response, auth.create_session(db, user, secret, settings.session_ttl_hours))
        return response

    @app.post("/api/auth/login")
    def api_login(body: LoginBody, request: Request, db: Session = Depends(get_db)):
        wait = check_rate_limit(request, body.email)
        if wait is not None:
            return JSONResponse(
                {"detail": TOO_MANY_ATTEMPTS}, status_code=429, headers={"Retry-After": str(int(wait))}
            )
        try:
            user = do_login(request, db, body.email, body.password)
        except auth.AuthError as exc:
            log.info("login failed ip=%s", client_ip(request))
            return JSONResponse({"detail": exc.message}, status_code=exc.status_code)
        response = JSONResponse(_user_json(user))
        set_session_cookie(response, auth.create_session(db, user, secret, settings.session_ttl_hours))
        return response

    @app.post("/api/auth/logout", status_code=204)
    def api_logout(request: Request, db: Session = Depends(get_db)):
        auth.end_session(db, request.cookies.get(settings.session_cookie_name), secret)
        response = Response(status_code=204)
        clear_session_cookie(response)
        return response

    @app.get("/api/me")
    def api_me(user: AdminUser = Depends(current_user)):
        return _user_json(user)

    return app


def __getattr__(name: str):
    """Build `app` from the environment the first time it is accessed."""
    # `uvicorn wizbot_admin.main:app` builds the app lazily so importing this module
    # (for example in tests) does not need environment variables or a database.
    if name == "app":
        logging.basicConfig(level=logging.INFO)
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
