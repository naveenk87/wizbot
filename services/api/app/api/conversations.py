"""The conversations read API: GET /v1/conversations and a conversation's messages (WIZ-11).

Purpose:
    Lets the admin interface and the chatbot read a business's stored WhatsApp conversations:
    the list (newest first, with the contact and a preview of the latest message, searchable by
    number or name), one conversation, and its messages with status and media. Every route is
    scoped to the caller's business; another business's conversation is a 404.

How it is used:
    Mounted through app.api.router under the "conversations" OpenAPI tag. Callers authenticate
    as described in app.api.auth. Queries live in app.services.conversations. Tested in
    tests/test_conversations_api.py and tests/api/test_conversations.py.

Contents:
    router: the APIRouter, prefix /v1/conversations.
    list_conversations(...): GET /v1/conversations.
    get_conversation(...): GET /v1/conversations/{conversation_id}.
    list_messages(...): GET /v1/conversations/{conversation_id}/messages.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.schemas.conversations import ConversationOut, ConversationPage, MessageOut, MessagePage
from app.services.conversations import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    ConversationReader,
    InvalidCursor,
    Order,
)

router = APIRouter(prefix="/v1/conversations", tags=["conversations"])

_BAD_CURSOR: dict[int | str, dict[str, Any]] = {
    400: {"description": "The cursor is not one this endpoint returned."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such conversation for the caller's business."}
}

Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE, description="Page size.")]
Cursor = Annotated[
    str | None, Query(max_length=512, description="next_cursor from the previous page.")
]


def _reader(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ConversationReader:
    return ConversationReader(session, caller.business_id)


Reader = Annotated[ConversationReader, Depends(_reader)]


@router.get("", response_model=ConversationPage, responses={**UNAUTHORIZED, **_BAD_CURSOR})
async def list_conversations(
    reader: Reader,
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
    q: Annotated[
        str | None,
        Query(max_length=256, description="Search the contact's WhatsApp number or name."),
    ] = None,
) -> ConversationPage:
    """The business's conversations, newest last message first, with cursor pagination."""
    try:
        rows, next_cursor = await reader.list_conversations(limit=limit, cursor=cursor, query=q)
    except InvalidCursor as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    items = [
        ConversationOut.from_rows(r.conversation, r.contact, r.last_message, r.stage) for r in rows
    ]
    return ConversationPage(items=items, next_cursor=next_cursor)


@router.get(
    "/{conversation_id}",
    response_model=ConversationOut,
    responses={**UNAUTHORIZED, **_NOT_FOUND},
)
async def get_conversation(conversation_id: uuid.UUID, reader: Reader) -> ConversationOut:
    """One conversation, with its contact and latest message."""
    row = await reader.get_conversation(conversation_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return ConversationOut.from_rows(row.conversation, row.contact, row.last_message, row.stage)


@router.get(
    "/{conversation_id}/messages",
    response_model=MessagePage,
    responses={**UNAUTHORIZED, **_BAD_CURSOR, **_NOT_FOUND},
)
async def list_messages(
    conversation_id: uuid.UUID,
    reader: Reader,
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
    order: Annotated[
        Order,
        Query(description="asc: oldest to newest. desc: newest first (a chat's latest page)."),
    ] = "asc",
) -> MessagePage:
    """A conversation's messages with status and media, with cursor pagination."""
    if not await reader.conversation_exists(conversation_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    try:
        rows, next_cursor = await reader.list_messages(
            conversation_id, limit=limit, cursor=cursor, order=order
        )
    except InvalidCursor as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    items = [MessageOut.from_rows(message, media) for message, media in rows]
    return MessagePage(items=items, next_cursor=next_cursor)
