"""The auto-reply switch API: GET/PUT /v1/auto-replies and the per-chat pause (WIZ-40).

Purpose:
    Lets the admin's Chats page turn auto-replies on or off for the whole business (off by
    default) and pause them for one conversation. Both are read by the auto-reply worker
    (app.services.auto_reply) when a job runs and again just before it sends, so a change
    stops replies straight away. AUTO_REPLY_ENABLED=false overrides every business; the GET
    says so in globally_enabled. Every route is scoped to the caller's business; another
    business's conversation is a 404.

How it is used:
    Mounted through app.api.router under the "auto-replies" OpenAPI tag. Callers authenticate
    as described in app.api.auth. Tested in tests/test_auto_reply.py and
    tests/api/test_auto_reply.py.

Contents:
    router: the APIRouter.
    get_auto_replies(...), put_auto_replies(...), put_conversation_auto_reply(...): the routes.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.auto_reply import AutoReplySetting
from app.schemas.auto_replies import AutoRepliesIn, AutoRepliesOut, PauseIn, PauseOut
from app.schemas.conversations import utc
from app.services.auto_reply import AutoReplyStore, ConversationNotFound

router = APIRouter(tags=["auto-replies"])

_BAD_BODY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such conversation for the caller's business."}
}


def _store(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AutoReplyStore:
    return AutoReplyStore(session, caller.business_id)


Store = Annotated[AutoReplyStore, Depends(_store)]


def _out(request: Request, row: AutoReplySetting | None) -> AutoRepliesOut:
    return AutoRepliesOut(
        enabled=bool(row and row.enabled),
        globally_enabled=bool(request.app.state.settings.auto_reply_enabled),
        updated_at=utc(row.updated_at) if row and row.updated_at else None,
        updated_by=row.updated_by if row else None,
    )


@router.get("/v1/auto-replies", response_model=AutoRepliesOut, responses={**UNAUTHORIZED})
async def get_auto_replies(request: Request, store: Store) -> AutoRepliesOut:
    """The business's auto-reply switch (off when never set)."""
    return _out(request, await store.get())


@router.put(
    "/v1/auto-replies",
    response_model=AutoRepliesOut,
    responses={**UNAUTHORIZED, **_BAD_BODY},
)
async def put_auto_replies(request: Request, body: AutoRepliesIn, store: Store) -> AutoRepliesOut:
    """Turn the business's auto-replies on or off."""
    return _out(request, await store.set(body.enabled, updated_by=body.updated_by))


@router.put(
    "/v1/conversations/{conversation_id}/auto-reply",
    response_model=PauseOut,
    responses={**UNAUTHORIZED, **_BAD_BODY, **_NOT_FOUND},
)
async def put_conversation_auto_reply(
    conversation_id: uuid.UUID, body: PauseIn, store: Store
) -> PauseOut:
    """Pause or resume auto-replies for one conversation."""
    try:
        paused = await store.set_paused(conversation_id, body.paused)
    except ConversationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found") from exc
    return PauseOut(conversation_id=conversation_id, paused=paused)
