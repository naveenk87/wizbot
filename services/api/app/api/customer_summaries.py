"""The customer summary API: /v1/contacts/{contact_id}/summary (WIZ-38).

Purpose:
    Lets the admin read, store, correct and clear the short summary of what a WhatsApp
    customer has told the business (name, travelling from, stay as mentioned, party, special
    requests...). GET returns it (404 when there is none yet), PUT stores one the summariser
    generated, PATCH applies an admin's corrections (and marks those fields admin-edited, so
    later PUTs keep them), DELETE clears it. Every route is scoped to the caller's business;
    another business's contact is a 404.

How it is used:
    Mounted through app.api.router under the "customer summaries" OpenAPI tag. Callers
    authenticate as described in app.api.auth. Logic lives in app.services.customer_summaries.

Contents:
    router: the APIRouter, prefix /v1/contacts.
    get_summary(...), put_summary(...), patch_summary(...), delete_summary(...).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.customer_summary import CustomerSummary
from app.schemas.conversations import utc
from app.schemas.customer_summaries import SummaryData, SummaryOut, SummaryPatch, SummaryPut
from app.services.customer_summaries import ContactNotFound, SummaryStore

router = APIRouter(prefix="/v1/contacts", tags=["customer summaries"])

_BAD_BODY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such contact for the caller's business."}
}
_NO_SUMMARY: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such contact for the caller's business, or no summary yet."}
}


def _store(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SummaryStore:
    return SummaryStore(session, caller.business_id)


Store = Annotated[SummaryStore, Depends(_store)]


def _not_found(detail: str = "Contact not found") -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=detail)


def _out(row: CustomerSummary) -> SummaryOut:
    return SummaryOut(
        data=SummaryData.model_validate(row.data or {}),
        summarised_through_message_id=row.summarised_through_message_id,
        summarised_at=utc(row.summarised_at) if row.summarised_at else None,
        model=row.model,
        admin_edited_fields=list(row.admin_edited_fields or []),
        created_at=utc(row.created_at),
        updated_at=utc(row.updated_at),
    )


@router.get(
    "/{contact_id}/summary",
    response_model=SummaryOut,
    responses={**UNAUTHORIZED, **_NO_SUMMARY},
)
async def get_summary(contact_id: uuid.UUID, store: Store) -> SummaryOut:
    """The contact's summary; 404 when there is none yet."""
    try:
        row = await store.get(contact_id)
    except ContactNotFound as exc:
        raise _not_found() from exc
    if row is None:
        raise _not_found("No summary yet")
    return _out(row)


@router.put(
    "/{contact_id}/summary",
    response_model=SummaryOut,
    responses={**UNAUTHORIZED, **_BAD_BODY, **_NOT_FOUND},
)
async def put_summary(contact_id: uuid.UUID, body: SummaryPut, store: Store) -> SummaryOut:
    """Store a generated summary. Fields an admin corrected keep their stored value."""
    try:
        return _out(await store.put(contact_id, body))
    except ContactNotFound as exc:
        raise _not_found() from exc


@router.patch(
    "/{contact_id}/summary",
    response_model=SummaryOut,
    responses={**UNAUTHORIZED, **_BAD_BODY, **_NOT_FOUND},
)
async def patch_summary(contact_id: uuid.UUID, body: SummaryPatch, store: Store) -> SummaryOut:
    """Correct some fields (null clears one). They are marked admin-edited, so the
    summariser never overwrites them. Creates the summary if there is none yet."""
    changes = body.model_dump(mode="json", include=body.model_fields_set)
    try:
        return _out(await store.patch(contact_id, changes))
    except ContactNotFound as exc:
        raise _not_found() from exc


@router.delete(
    "/{contact_id}/summary",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**UNAUTHORIZED, **_NOT_FOUND},
)
async def delete_summary(contact_id: uuid.UUID, store: Store) -> Response:
    """Clear the contact's summary (no error when there is none)."""
    try:
        await store.delete(contact_id)
    except ContactNotFound as exc:
        raise _not_found() from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
