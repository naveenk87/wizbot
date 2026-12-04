"""The customer stage API: GET/PUT /v1/contacts/{contact_id}/stage and its history (WIZ-39).

Purpose:
    Lets the admin's Chats page read and set where a customer is in their journey (enquirer,
    booked guest, current occupant, past guest) with confirmed stay dates, and lets the reply
    code (WIZ-12) read the stage it picks the answer prompt by. Every route is scoped to the
    caller's business; another business's contact is a 404. The customer and the model never
    reach these routes.

How it is used:
    Mounted through app.api.router under the "customer stages" OpenAPI tag. Callers
    authenticate as described in app.api.auth. Logic lives in app.services.customer_stages.

Contents:
    router: the APIRouter, prefix /v1/contacts.
    get_stage(...), put_stage(...), list_stage_events(...): the three routes.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.customer_stage import StageSource
from app.schemas.customer_stages import StageEventOut, StageEventPage, StageIn, StageOut
from app.services.customer_stages import ContactNotFound, StageStore

router = APIRouter(prefix="/v1/contacts", tags=["customer stages"])

_BAD_BODY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such contact for the caller's business."}
}


def _store(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StageStore:
    return StageStore(session, caller.business_id)


Store = Annotated[StageStore, Depends(_store)]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail="Contact not found")


@router.get(
    "/{contact_id}/stage", response_model=StageOut, responses={**UNAUTHORIZED, **_NOT_FOUND}
)
async def get_stage(contact_id: uuid.UUID, store: Store) -> StageOut:
    """The contact's stage; enquirer when the business has never set one."""
    try:
        return StageOut.from_view(await store.get(contact_id))
    except ContactNotFound as exc:
        raise _not_found() from exc


@router.put(
    "/{contact_id}/stage",
    response_model=StageOut,
    responses={**UNAUTHORIZED, **_BAD_BODY, **_NOT_FOUND},
)
async def put_stage(contact_id: uuid.UUID, body: StageIn, store: Store) -> StageOut:
    """Set the stage and confirmed dates. A change of stage is recorded in the history;
    the same stage and dates again changes nothing."""
    try:
        view, _ = await store.set(
            contact_id,
            body.stage,
            check_in=body.check_in,
            check_out=body.check_out,
            source=StageSource(body.source),
            changed_by=body.changed_by,
        )
    except ContactNotFound as exc:
        raise _not_found() from exc
    return StageOut.from_view(view)


@router.get(
    "/{contact_id}/stage/events",
    response_model=StageEventPage,
    responses={**UNAUTHORIZED, **_NOT_FOUND},
)
async def list_stage_events(contact_id: uuid.UUID, store: Store) -> StageEventPage:
    """The contact's stage changes, newest first."""
    try:
        rows = await store.events(contact_id)
    except ContactNotFound as exc:
        raise _not_found() from exc
    return StageEventPage(items=[StageEventOut.from_row(r) for r in rows])
