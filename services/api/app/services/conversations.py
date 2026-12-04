"""Reading a business's conversations and messages, one page at a time (WIZ-11).

Purpose:
    The queries behind GET /v1/conversations and GET /v1/conversations/{id}/messages. Every
    query filters on the caller's business_id, so a conversation of another business looks the
    same as one that doesn't exist. Pages use keyset (cursor) pagination on (timestamp, id), so
    they don't overlap or skip rows the way offsets do when new messages arrive. A conversation
    that gets a new message moves to the top of the list, so a client paging through the list
    while messages arrive can see it again on the first page, but never twice in later pages.

How it is used:
    app.api.conversations builds a ConversationReader on the request's session. Cursors are
    opaque to clients: encode_cursor/decode_cursor turn (timestamp, id) into a URL-safe string,
    and InvalidCursor becomes a 400. Tested in tests/test_conversations_api.py (SQLite) and
    tests/api/test_conversations.py (Postgres).

Contents:
    MAX_PAGE_SIZE, DEFAULT_PAGE_SIZE: page size limits.
    InvalidCursor: a cursor that wasn't produced by this API, or for another ordering.
    encode_cursor(kind, at, id), decode_cursor(kind, cursor): the cursor format.
    ConversationReader: list_conversations, get_conversation, list_messages.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, Select, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.models.auto_reply import ReplyJob
from app.models.customer_stage import CustomerStage, CustomerStageKey
from app.models.messaging import Contact, Conversation, Media, Message
from app.schemas.conversations import utc

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

Order = Literal["asc", "desc"]


class InvalidCursor(ValueError):
    """The cursor can't be decoded, or was made for a different list or ordering."""


def encode_cursor(kind: str, at: datetime, row_id: uuid.UUID) -> str:
    """An opaque, URL-safe cursor pointing just after the row (at, row_id) in list `kind`."""
    raw = json.dumps([kind, utc(at).isoformat(), str(row_id)], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(kind: str, cursor: str) -> tuple[datetime, uuid.UUID]:
    """The (timestamp, id) a cursor points after. Raises InvalidCursor."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        cursor_kind, at, row_id = json.loads(raw)
        if cursor_kind != kind:
            raise InvalidCursor("cursor is for a different list or order")
        return utc(datetime.fromisoformat(at)), uuid.UUID(row_id)
    except InvalidCursor:
        raise
    except (binascii.Error, ValueError, TypeError) as exc:
        raise InvalidCursor("cursor is not valid") from exc


def _after(
    at_column: InstrumentedAttribute[datetime],
    id_column: InstrumentedAttribute[uuid.UUID],
    at: datetime,
    row_id: uuid.UUID,
    *,
    descending: bool,
) -> ColumnElement[bool]:
    """Rows strictly after (at, row_id) in (at_column, id_column) order."""
    if descending:
        return or_(at_column < at, and_(at_column == at, id_column < row_id))
    return or_(at_column > at, and_(at_column == at, id_column > row_id))


def _like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass
class ConversationRow:
    """A conversation with its contact, latest message (None if it has none) and the
    contact's stage (WIZ-39; None when never set, which means enquirer)."""

    conversation: Conversation
    contact: Contact
    last_message: Message | None
    stage: CustomerStageKey | None = None


class ConversationReader:
    """Reads one business's conversations and messages."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    def _conversations(self) -> Select[Conversation, Contact, Message, CustomerStageKey]:
        latest_message_id = (
            select(Message.id)
            .where(
                Message.business_id == Conversation.business_id,
                Message.conversation_id == Conversation.id,
            )
            .order_by(Message.sent_at.desc(), Message.id.desc())
            .limit(1)
            .correlate(Conversation)
            .scalar_subquery()
        )
        return (
            select(Conversation, Contact, Message, CustomerStage.stage)
            .join(
                Contact,
                and_(
                    Contact.business_id == Conversation.business_id,
                    Contact.id == Conversation.contact_id,
                ),
            )
            .outerjoin(Message, Message.id == latest_message_id)
            .outerjoin(
                CustomerStage,
                and_(
                    CustomerStage.business_id == Contact.business_id,
                    CustomerStage.contact_id == Contact.id,
                ),
            )
            .where(Conversation.business_id == self.business_id)
        )

    async def list_conversations(
        self, *, limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None, query: str | None = None
    ) -> tuple[list[ConversationRow], str | None]:
        """A page of conversations, newest last message first, and the next page's cursor.

        `query` matches the contact's WhatsApp number or profile name, case-insensitively,
        anywhere in the value. A leading + and spaces are ignored for the number.
        """
        stmt = self._conversations()
        if query and query.strip():
            text = query.strip()
            phone = text.lstrip("+").replace(" ", "")
            conditions = [Contact.profile_name.ilike(_like_pattern(text), escape="\\")]
            if phone:
                conditions.append(Contact.wa_id.ilike(_like_pattern(phone), escape="\\"))
            stmt = stmt.where(or_(*conditions))
        if cursor:
            at, row_id = decode_cursor("conversations", cursor)
            stmt = stmt.where(
                _after(Conversation.last_message_at, Conversation.id, at, row_id, descending=True)
            )
        stmt = stmt.order_by(Conversation.last_message_at.desc(), Conversation.id.desc()).limit(
            limit + 1
        )
        rows = [ConversationRow(*row) for row in (await self.session.execute(stmt)).all()]
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1].conversation
            next_cursor = encode_cursor("conversations", last.last_message_at, last.id)
        return rows, next_cursor

    async def get_conversation(self, conversation_id: uuid.UUID) -> ConversationRow | None:
        """One conversation of this business, or None."""
        stmt = self._conversations().where(Conversation.id == conversation_id)
        row = (await self.session.execute(stmt)).first()
        return ConversationRow(*row) if row else None

    async def conversation_exists(self, conversation_id: uuid.UUID) -> bool:
        """Whether this business has the conversation."""
        stmt = select(Conversation.id).where(
            Conversation.business_id == self.business_id, Conversation.id == conversation_id
        )
        return (await self.session.execute(stmt)).first() is not None

    async def list_messages(
        self,
        conversation_id: uuid.UUID,
        *,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
        order: Order = "asc",
    ) -> tuple[list[tuple[Message, Media | None, ReplyJob | None, bool]], str | None]:
        """A page of a conversation's messages with their media, reply job (inbound, WIZ-40)
        and whether an auto-reply sent them (outbound), and the next page's cursor.

        order "asc" is oldest to newest; "desc" is newest first, for loading a chat's latest
        messages and then older ones. The caller checks the conversation exists first.
        """
        descending = order == "desc"
        kind = f"messages-{order}"
        sender = aliased(ReplyJob)
        sent_by_auto_reply = (
            exists()
            .where(
                sender.business_id == Message.business_id, sender.outbound_message_id == Message.id
            )
            .correlate(Message)
        )
        stmt = (
            select(Message, Media, ReplyJob, sent_by_auto_reply)
            .outerjoin(
                Media,
                and_(Media.business_id == Message.business_id, Media.message_id == Message.id),
            )
            .outerjoin(
                ReplyJob,
                and_(
                    ReplyJob.business_id == Message.business_id, ReplyJob.message_id == Message.id
                ),
            )
            .where(
                Message.business_id == self.business_id,
                Message.conversation_id == conversation_id,
            )
        )
        if cursor:
            at, row_id = decode_cursor(kind, cursor)
            stmt = stmt.where(
                _after(Message.sent_at, Message.id, at, row_id, descending=descending)
            )
        if descending:
            stmt = stmt.order_by(Message.sent_at.desc(), Message.id.desc())
        else:
            stmt = stmt.order_by(Message.sent_at.asc(), Message.id.asc())
        rows = list((await self.session.execute(stmt.limit(limit + 1))).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1][0]
            next_cursor = encode_cursor(kind, last.sent_at, last.id)
        return [
            (message, media, job, bool(auto)) for message, media, job, auto in rows
        ], next_cursor
