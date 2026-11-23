"""Health check endpoint (GET /health).

Purpose:
    Reports whether the service is up and its database reachable, for load balancers, Docker
    health checks and uptime monitors.

How it is used:
    Mounted through app.api.router. The endpoint opens a connection on app.state.engine (set by
    the lifespan in app.main) and runs SELECT 1. Covered by tests/test_health.py (SQLite) and
    tests/api/test_health.py (Postgres).

Contents:
    router: the APIRouter for this module.
    HealthResponse: the response body (status, service, database).
    health(request, response): 200 when the database answers, 503 and "degraded" when not.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    """Body of GET /health: overall status, service name and database status."""

    status: Literal["ok", "degraded"]
    service: str
    database: Literal["ok", "error"]


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "The database can't be reached"}},
)
async def health(request: Request, response: Response) -> HealthResponse:
    """Service and database status. Returns 503 when the database can't be reached."""
    database: Literal["ok", "error"] = "ok"
    try:
        async with request.app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        logger.exception("database health check failed")
        database = "error"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthResponse(
        status="ok" if database == "ok" else "degraded",
        service="wizbot-api",
        database=database,
    )
