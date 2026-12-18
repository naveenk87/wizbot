"""FastAPI application factory. Run with `make run` or `uvicorn app.main:app`.

Purpose:
    Builds the WizBot API app: settings, JSON logging, routes, the database engine, the
    webhook's business resolver and background processor, the webhook call log with its
    hourly purge of expired rows, the hourly customer stage date job (WIZ-39), the daily
    customer summary retention clean-up (WIZ-38), the auto-reply worker (WIZ-40, only when
    AUTO_REPLY_ENABLED), the WhatsApp send service (WIZ-12, also the auto-replies' sender), and
    the signed media links of the conversations API.

How it is used:
    uvicorn serves the module-level `app` (see the Makefile and Dockerfile). Tests call
    create_app() with their own Settings and, optionally, a fake business_resolver or
    webhook_processor (see tests/conftest.py and tests/test_whatsapp_webhook.py).

Contents:
    create_app(settings, *, business_resolver, webhook_processor, reply_sender): build and
        wire the app.
    app: the app built from environment settings, for uvicorn.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import compile_path

from app.api import router
from app.api.whatsapp import add_webhook_schemas
from app.config import Settings, get_settings
from app.db import make_engine, make_sessionmaker
from app.logging import RequestContextMiddleware, configure_logging
from app.services.admin_client import TIMEOUT_MARGIN_SECONDS, AdminClient
from app.services.auto_reply import (
    AutoReplyConfig,
    ReplySender,
    ReplyWorker,
    reply_loop,
)
from app.services.availability import (
    AvailabilityConfig,
    AvailabilityService,
    MeruSyncBookNowProvider,
    availability_loop,
)
from app.services.chat_reset import ChatResetter
from app.services.customer_stages import advance_loop
from app.services.customer_summaries import purge_loop as summary_purge_loop
from app.services.media import (
    GraphMediaClient,
    MediaDownloader,
    SettingsAccessTokenProvider,
    storage_from_settings,
)
from app.services.media_links import media_links_from_settings
from app.services.message_store import MessageStore
from app.services.webhook_log import WebhookLog, purge_loop
from app.services.whatsapp_send import GraphSendClient, SendService, SettingsPhoneNumberProvider
from app.services.whatsapp_webhook import (
    BusinessResolver,
    LoggingProcessor,
    SettingsBusinessResolver,
    WebhookProcessor,
)

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"}


def make_http_client(settings: Settings) -> httpx.AsyncClient:
    """The client for Graph API calls (media downloads, sends). Tests swap it for a mocked
    transport. Sends pass their own, shorter timeout per request."""
    return httpx.AsyncClient(timeout=settings.media_download_timeout_seconds)


def create_app(
    settings: Settings | None = None,
    *,
    business_resolver: BusinessResolver | None = None,
    webhook_processor: WebhookProcessor | None = None,
    reply_sender: ReplySender | None = None,
) -> FastAPI:
    """Build the API app.

    With no arguments everything comes from the environment. Tests pass their own Settings, and
    can replace the business resolver or the webhook processor (MessageStore by default).
    reply_sender is how auto-replies are sent (WIZ-40); by default the WIZ-12 SendService that
    the lifespan builds (app.state.send_service), which saves each message first and calls the
    Graph API.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    auto_reply = AutoReplyConfig.from_settings(settings)
    availability_config = AvailabilityConfig.from_settings(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        http = make_http_client(settings)
        storage = storage_from_settings(settings)
        tokens = SettingsAccessTokenProvider(settings.whatsapp_access_token)
        app.state.send_service = SendService(
            app.state.sessionmaker,
            GraphSendClient(
                http,
                base_url=settings.whatsapp_graph_base_url,
                api_version=settings.whatsapp_api_version,
                timeout=settings.whatsapp_send_timeout_seconds,
            ),
            tokens=tokens,
            numbers=SettingsPhoneNumberProvider.from_settings(settings),
            attempts=settings.whatsapp_send_attempts,
            backoff_seconds=settings.whatsapp_send_backoff_seconds,
            window_hours=settings.whatsapp_service_window_hours,
        )
        if app.state.reply_sender is None:
            app.state.reply_sender = app.state.send_service
        app.state.media_links = media_links_from_settings(settings, storage)
        # Room availability and rates from MeruSync Book Now (WIZ-49); built when off too, so
        # its routes answer.
        app.state.availability = AvailabilityService(
            app.state.sessionmaker,
            availability_config,
            MeruSyncBookNowProvider(
                http,
                timeout=availability_config.fetch_timeout_seconds,
                attempts=availability_config.fetch_attempts,
                horizon_days=availability_config.horizon_days,
            ),
        )
        if webhook_processor is None:
            # Webhook messages are stored in the database once there is one to store them in.
            media = MediaDownloader(
                app.state.sessionmaker,
                graph=GraphMediaClient(
                    http,
                    base_url=settings.whatsapp_graph_base_url,
                    api_version=settings.whatsapp_api_version,
                    max_bytes=settings.media_max_bytes,
                ),
                storage=storage,
                tokens=tokens,
                attempts=settings.media_download_attempts,
                backoff_seconds=settings.media_download_backoff_seconds,
            )
            chat_reset = (
                ChatResetter(app.state.sessionmaker, sender=app.state.send_service, storage=storage)
                if settings.chat_reset_enabled
                else None
            )
            app.state.webhook_processor = MessageStore(
                app.state.sessionmaker,
                media=media,
                auto_reply=auto_reply,
                chat_reset=chat_reset,
                status_match_wait_seconds=settings.whatsapp_status_match_wait_seconds,
                team_reply_on_unknown_status=settings.team_reply_pause_on_unknown_status,
            )
        purge_task: asyncio.Task[None] | None = None
        if settings.webhook_log_enabled:
            webhook_log = WebhookLog(
                app.state.sessionmaker,
                retention_days=settings.webhook_log_retention_days,
                max_body_bytes=settings.webhook_log_max_body_bytes,
            )
            app.state.webhook_log = webhook_log
            if settings.webhook_log_retention_days > 0:
                purge_task = asyncio.create_task(
                    purge_loop(webhook_log, settings.webhook_log_purge_interval_seconds)
                )
        stage_task: asyncio.Task[None] | None = None
        if settings.customer_stages_enabled and settings.customer_stage_auto_advance:
            stage_task = asyncio.create_task(
                advance_loop(
                    app.state.sessionmaker,
                    timezone=settings.customer_stage_timezone,
                    interval_seconds=settings.customer_stage_check_interval_seconds,
                )
            )
        summary_task: asyncio.Task[None] | None = None
        if settings.customer_summary_retention_days > 0:
            summary_task = asyncio.create_task(
                summary_purge_loop(
                    app.state.sessionmaker,
                    retention_days=settings.customer_summary_retention_days,
                )
            )
        availability_task: asyncio.Task[None] | None = None
        if availability_config.enabled and availability_config.properties:
            availability_task = asyncio.create_task(availability_loop(app.state.availability))
        reply_task: asyncio.Task[None] | None = None
        if auto_reply.enabled:
            worker = ReplyWorker(
                app.state.sessionmaker,
                auto_reply,
                admin=AdminClient(
                    http,
                    base_url=settings.admin_base_url,
                    key=settings.admin_internal_key,
                    timeout=settings.answer_timeout_seconds + TIMEOUT_MARGIN_SECONDS,
                ),
                sender=app.state.reply_sender,
                availability=app.state.availability,
            )
            reply_task = asyncio.create_task(
                reply_loop(worker, interval_seconds=auto_reply.poll_interval_seconds)
            )
        yield
        for task in (purge_task, stage_task, summary_task, availability_task, reply_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await http.aclose()
        await engine.dispose()

    app = FastAPI(title="WizBot API", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.business_resolver = business_resolver or SettingsBusinessResolver.from_settings(
        settings
    )
    # Replaced by MessageStore when the lifespan starts, unless a processor was passed in.
    app.state.webhook_processor = webhook_processor or LoggingProcessor()
    # The lifespan fills this in with its SendService unless a sender was passed in.
    app.state.reply_sender = reply_sender
    # Disabled until the lifespan has a database to write to (and stays so when
    # WEBHOOK_LOG_ENABLED is false).
    app.state.webhook_log = WebhookLog(None)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(router)
    add_webhook_schemas(app)

    @app.exception_handler(StarletteHTTPException)
    async def allow_all_methods_on_405(request: Request, exc: StarletteHTTPException) -> Response:
        """Starlette's 405 lists only the first matching route's methods in Allow. List every
        documented method for the path instead (e.g. GET and POST on /webhooks/whatsapp)."""
        if exc.status_code == 405:
            methods: set[str] = set()
            for template, operations in app.openapi().get("paths", {}).items():
                regex, _, _ = compile_path(template)
                if regex.match(request.url.path):
                    methods |= {m.upper() for m in operations if m.upper() in HTTP_METHODS}
            if methods:
                exc.headers = {**(exc.headers or {}), "Allow": ", ".join(sorted(methods))}
        return await http_exception_handler(request, exc)

    return app


app = create_app()
