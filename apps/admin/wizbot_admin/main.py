"""WizBot admin app: builds the FastAPI app and wires its routers behind one auth guard.

Purpose:
    The FastAPI app where a business signs up, signs in, reads its WhatsApp chats, reads the
    log of WhatsApp webhook calls, manages its knowledge base, and (later) connects WhatsApp. This
    module only assembles it: database, shared state, middleware, static files and routers.

How it is used:
    Run with `uvicorn wizbot_admin.main:app` (see apps/admin/README.md and the Dockerfile);
    `app` is built lazily on first access. Tests call create_app(settings) directly, passing
    `conversations=` to swap the messaging API client for one on a mock transport, and
    `knowledge=` for a fake or inline ingestion pipeline (wizbot_admin.ingestion).

Contents:
    create_app(settings, conversations, knowledge): build the app and set app.state (settings,
    conversations, knowledge, models, engine, session_factory, webhook_log, the rate limiters).
    app: the module-level app, created from the environment on first access.

Layout (WIZ-30):
    routers/: auth (login, signup, logout, /api/auth/*, /api/me), dashboard (/, /health),
    chats (/chats...), webhook_log (/webhook-log..., /api/webhook-events...),
    knowledge (/knowledge..., /api/knowledge...), ask (/ask..., /api/ask; WIZ-34).
    middleware.py: the auth guard and PUBLIC_PATHS. deps.py: get_db, current_user.
    sessions.py: session cookie, rate limits, log-in. templating.py: templates and render().
    db.py: make_engine. ingestion/: knowledge ingestion (WIZ-5). ai/: model registry (WIZ-32).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import sessionmaker

from .ai import load_registry, use_registry
from .config import Settings
from .conversations import ConversationsClient
from .db import make_engine
from .ingestion import build_pipeline
from .knowledge import KnowledgePipeline, call_hook
from .middleware import auth_guard
from .models import Base, add_missing_columns
from .routers import ROUTERS
from .security import RateLimiter
from .stages import check_stage_prompts
from .templating import BASE_DIR
from .webhook_log import WebhookLogReader


def create_app(
    settings: Settings | None = None,
    conversations: ConversationsClient | None = None,
    knowledge: KnowledgePipeline | None = None,
) -> FastAPI:
    """Build the admin app: database, rate limiters, auth guard, pages and JSON API."""
    settings = settings or Settings.from_env()
    settings.validate()
    check_stage_prompts()  # WIZ-39: a missing ai/stages/<stage>.yaml stops start-up

    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)  # plus columns added later (WIZ-36), until Alembic
    add_missing_columns(engine)
    # The webhook call log lives in the API's database, which is usually this one too.
    log_url = settings.effective_webhook_log_database_url
    log_engine = engine if log_url == settings.database_url else make_engine(log_url)

    # Contacts and messages come from the messaging API (WIZ-11), never its tables.
    conversations = conversations or ConversationsClient(
        settings.api_base_url, settings.api_service_key
    )

    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    use_registry(models := load_registry(settings))  # WIZ-32 models; bad config stops start-up
    knowledge = knowledge or build_pipeline(settings, models)
    call_hook(knowledge, "attach", engine, session_factory)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        call_hook(knowledge, "start")
        yield
        conversations.close()
        call_hook(knowledge, "close")
        models.close()

    app = FastAPI(
        title="WizBot admin", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.settings = settings
    app.state.conversations = conversations
    app.state.knowledge = knowledge
    app.state.models = models
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.webhook_log = WebhookLogReader(log_engine)
    # Per email+IP (stops guessing one account) and per IP (stops spraying many accounts).
    app.state.account_limiter = RateLimiter(
        settings.login_rate_limit_attempts, settings.login_rate_limit_window_seconds
    )
    app.state.ip_limiter = RateLimiter(
        settings.login_rate_limit_ip_attempts, settings.login_rate_limit_window_seconds
    )

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.middleware("http")(auth_guard)
    for router in ROUTERS:
        app.include_router(router)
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
