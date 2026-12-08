"""Availability routes for the admin (WIZ-47).

Purpose:
    GET /v1/availability returns the caller's business's cached iCal feeds (blocked nights as
    date ranges, when each was fetched, its last status and whether the data is stale), for
    the admin's Ask page preview and Availability page. POST /v1/availability/refresh fetches
    the business's feeds now. GET /v1/contacts/{id}/availability-check returns the contact's
    last availability check, for the Chats page's right panel. Feed URLs never appear.

How it is used:
    Mounted by app.api.router. Service-key auth with X-Business-Id, like the other /v1 routes.
    app.state.availability is the AvailabilityService (app.main builds it, enabled or not).

Contents:
    router: the three routes.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.schemas.availability import AvailabilityOut, CheckOut, CheckResult
from app.schemas.conversations import utc
from app.services.availability import AvailabilityService

router = APIRouter(tags=["availability"])

_NO_CHECK: dict[int | str, dict[str, Any]] = {
    404: {"description": "No availability check for this contact of the caller's business."}
}

CallerDep = Annotated[Caller, Depends(require_caller)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _service(request: Request) -> AvailabilityService:
    service: AvailabilityService = request.app.state.availability
    return service


@router.get("/v1/availability", response_model=AvailabilityOut, responses={**UNAUTHORIZED})
async def get_availability(
    request: Request, caller: CallerDep, session: SessionDep
) -> dict[str, Any]:
    """The business's availability feeds as last fetched; reading never fetches."""
    return await _service(request).snapshot(session, caller.business_id)


@router.post("/v1/availability/refresh", response_model=AvailabilityOut, responses={**UNAUTHORIZED})
async def refresh_availability(
    request: Request, caller: CallerDep, session: SessionDep
) -> dict[str, Any]:
    """Fetch the business's feeds now, then return them as GET /v1/availability does."""
    service = _service(request)
    await service.refresh(caller.business_id, force=True)
    return await service.snapshot(session, caller.business_id)


@router.get(
    "/v1/contacts/{contact_id}/availability-check",
    response_model=CheckOut,
    responses={**UNAUTHORIZED, **_NO_CHECK},
)
async def get_availability_check(
    request: Request, contact_id: uuid.UUID, caller: CallerDep, session: SessionDep
) -> CheckOut:
    """The contact's last availability check; 404 when there is none."""
    row = await _service(request).last_check(session, caller.business_id, contact_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No availability check yet")
    return CheckOut(
        contact_id=row.contact_id,
        conversation_id=row.conversation_id,
        checked_at=utc(row.checked_at),
        status=row.status,
        check_in=row.check_in,
        check_out=row.check_out,
        result=CheckResult.model_validate(row.result or {}),
    )
