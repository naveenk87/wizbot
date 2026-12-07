"""The conversations read API: GET /v1/conversations and a conversation's messages (WIZ-11).

Purpose:
    Lets the admin interface and the chatbot read a business's stored WhatsApp conversations:
    the list (newest first, with the contact and a preview of the latest message, searchable by
    number or name), one conversation, and its messages with status and media; and send a text
    reply into one (WIZ-12). Every route is scoped to the caller's business; another business's
    conversation is a 404.

How it is used:
    Mounted through app.api.router under the "conversations" OpenAPI tag. Callers authenticate
    as described in app.api.auth. Queries live in app.services.conversations. Tested in
    tests/test_conversations_api.py and tests/api/test_conversations.py.

Contents:
    router: the APIRouter, prefix /v1/conversations.
    list_conversations(...): GET /v1/conversations.
    get_conversation(...): GET /v1/conversations/{conversation_id}.
    list_messages(...): GET /v1/conversations/{conversation_id}/messages.
    send_message(...): POST /v1/conversations/{conversation_id}/messages (WIZ-12): send a text
        reply through app.services.whatsapp_send.
    put_ai_history(...): PUT /v1/conversations/{conversation_id}/ai-history (WIZ-43): clear or
        restore the chat history the answer prompt gets; messages are kept.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.messaging import Message
from app.schemas.conversations import (
    AiHistoryIn,
    AiHistoryOut,
    ConversationOut,
    ConversationPage,
    MessageOut,
    MessagePage,
    SendFailedOut,
    SendMessageIn,
)
from app.services import chat_history
from app.services.conversations import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    ConversationReader,
    InvalidCursor,
    Order,
)
from app.services.whatsapp_send import (
    ConversationNotFound,
    InvalidText,
    OutsideServiceWindow,
    SendFailed,
    SendService,
    WhatsAppNotConfigured,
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
    items = [MessageOut.from_rows(*row) for row in rows]
    return MessagePage(items=items, next_cursor=next_cursor)


_SEND_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."},
    422: {
        "description": (
            "Invalid body, or the customer's last message is outside WhatsApp's 24-hour "
            "customer service window (type outside_service_window); nothing is sent."
        )
    },
    502: {
        "model": SendFailedOut,
        "description": "WhatsApp refused the message or could not be reached; stored as failed.",
    },
    503: {"description": "WhatsApp is not connected for this business."},
}


@router.post(
    "/{conversation_id}/messages",
    response_model=MessageOut,
    status_code=status.HTTP_201_CREATED,
    responses={**UNAUTHORIZED, **_NOT_FOUND, **_SEND_RESPONSES},
)
async def send_message(
    conversation_id: uuid.UUID,
    body: SendMessageIn,
    request: Request,
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MessageOut | JSONResponse:
    """Send a text message to the conversation's customer (internal: the chatbot, the admin).

    The message is stored before the Graph API call and returned with its status: "sent" with
    WhatsApp's id, after which status webhooks move it to delivered and read.
    """
    sender: SendService = request.app.state.send_service
    try:
        sent = await sender.send_text(caller.business_id, conversation_id, body.text)
    except ConversationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found") from exc
    except InvalidText as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"loc": ["body", "text"], "msg": str(exc), "type": "invalid_text"}],
        ) from exc
    except OutsideServiceWindow as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[
                {
                    "loc": ["path", "conversation_id"],
                    "msg": str(exc),
                    "type": "outside_service_window",
                }
            ],
        ) from exc
    except WhatsAppNotConfigured as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except SendFailed as exc:
        failed = await session.get(Message, exc.message_id)
        assert failed is not None
        out = SendFailedOut(detail=str(exc), message=MessageOut.from_rows(failed, None))
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY, content=out.model_dump(mode="json")
        )
    message = await session.scalar(select(Message).where(Message.id == sent.message_id))
    assert message is not None
    return MessageOut.from_rows(message, None)


@router.put(
    "/{conversation_id}/ai-history",
    response_model=AiHistoryOut,
    responses={
        **UNAUTHORIZED,
        **_NOT_FOUND,
        400: {"description": "The body can't be parsed (not UTF-8 JSON)."},
    },
)
async def put_ai_history(
    conversation_id: uuid.UUID,
    body: AiHistoryIn,
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AiHistoryOut:
    """Clear (cleared true) or restore (false) the conversation's AI history (WIZ-43).

    Clearing sets the cutoff to now: auto-replies then get no chat history from before it, and
    the next reply counts as the first (welcome line). Messages stay stored and listed, and
    the customer summary is kept.
    """
    clearer = chat_history.HistoryClearer(session, caller.business_id)
    try:
        result = await clearer.set(
            conversation_id,
            cleared=body.cleared,
            changed_by=body.changed_by,
        )
    except chat_history.ConversationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found") from exc
    return AiHistoryOut(
        conversation_id=result.conversation_id,
        history_cleared_at=result.history_cleared_at,
        history_cleared_by=result.history_cleared_by,
    )
