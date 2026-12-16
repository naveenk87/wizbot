"""The guest details API: /v1/contacts/{contact_id}/guest-details (WIZ-75).

Purpose:
    Lets the admin read, correct and clear the structured details a WhatsApp guest gave for
    their stay (name, dates, nights, party, chosen rooms, special requests), stored against
    the chat. Auto-replies fill them (app.services.auto_reply); GET returns them (404 when
    there are none yet), PATCH applies an admin's corrections (marked admin-edited, so replies
    never overwrite them), DELETE clears them. Every route is scoped to the caller's
    business; another business's contact is a 404.

How it is used:
    Mounted through app.api.router under the "guest details" OpenAPI tag. Callers
    authenticate as described in app.api.auth. Logic lives in app.services.guest_details.

Contents:
    router: the APIRouter, prefix /v1/contacts.
    get_guest_details(...), patch_guest_details(...), delete_guest_details(...).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.guest_details import GuestDetails
from app.schemas.conversations import utc
from app.schemas.guest_details import (
    GUEST_FIELDS,
    GuestDetailsData,
    GuestDetailsOut,
    GuestDetailsPatch,
)
from app.services.guest_details import ContactNotFound, GuestDetailsStore

router = APIRouter(prefix="/v1/contacts", tags=["guest details"])

_BAD_BODY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such contact for the caller's business."}
}
_NO_DETAILS: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such contact for the caller's business, or no details yet."}
}


def _store(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GuestDetailsStore:
    return GuestDetailsStore(session, caller.business_id)


Store = Annotated[GuestDetailsStore, Depends(_store)]


def _not_found(detail: str = "Contact not found") -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=detail)


def _out(row: GuestDetails) -> GuestDetailsOut:
    return GuestDetailsOut(
        data=GuestDetailsData.model_validate({f: getattr(row, f) for f in GUEST_FIELDS}),
        admin_edited_fields=list(row.admin_edited_fields or []),
        updated_through_message_id=row.updated_through_message_id,
        created_at=utc(row.created_at),
        updated_at=utc(row.updated_at),
    )


@router.get(
    "/{contact_id}/guest-details",
    response_model=GuestDetailsOut,
    responses={**UNAUTHORIZED, **_NO_DETAILS},
)
async def get_guest_details(contact_id: uuid.UUID, store: Store) -> GuestDetailsOut:
    """The contact's guest details; 404 when there are none yet."""
    try:
        row = await store.get(contact_id)
    except ContactNotFound as exc:
        raise _not_found() from exc
    if row is None:
        raise _not_found("No guest details yet")
    return _out(row)


@router.patch(
    "/{contact_id}/guest-details",
    response_model=GuestDetailsOut,
    responses={**UNAUTHORIZED, **_BAD_BODY, **_NOT_FOUND},
)
async def patch_guest_details(
    contact_id: uuid.UUID, body: GuestDetailsPatch, store: Store
) -> GuestDetailsOut:
    """Correct some fields (null clears one). They are marked admin-edited, so replies never
    overwrite them. Creates the details if there are none yet."""
    changes = body.model_dump(include=body.model_fields_set)
    try:
        return _out(await store.patch(contact_id, changes))
    except ContactNotFound as exc:
        raise _not_found() from exc


@router.delete(
    "/{contact_id}/guest-details",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**UNAUTHORIZED, **_NOT_FOUND},
)
async def delete_guest_details(contact_id: uuid.UUID, store: Store) -> Response:
    """Clear the contact's guest details (no error when there are none)."""
    try:
        await store.delete(contact_id)
    except ContactNotFound as exc:
        raise _not_found() from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
