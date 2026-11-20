"""FastAPI application factory. Run with `make run` or `uvicorn app.main:app`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import router
from app.config import Settings, get_settings
from app.db import make_engine, make_sessionmaker
from app.logging import RequestContextMiddleware, configure_logging
from app.services.whatsapp_webhook import (
    BusinessResolver,
    LoggingProcessor,
    SettingsBusinessResolver,
    WebhookProcessor,
)


def create_app(
    settings: Settings | None = None,
    *,
    business_resolver: BusinessResolver | None = None,
    webhook_processor: WebhookProcessor | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        yield
        await engine.dispose()

    app = FastAPI(title="WizBot API", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.business_resolver = business_resolver or SettingsBusinessResolver.from_settings(
        settings
    )
    app.state.webhook_processor = webhook_processor or LoggingProcessor()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(router)
    return app


app = create_app()
