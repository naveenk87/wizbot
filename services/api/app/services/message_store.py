"""Stores inbound WhatsApp messages: the webhook's background processor (WIZ-9).

Purpose:
    For each message, in one transaction: upsert the contact, find or create the conversation,
    and insert the message. The insert skips a wa_message_id that is already stored, and then
    the whole transaction is rolled back, so a repeated delivery changes nothing at all. Every
    read and write is keyed by the business the webhook resolved, and the composite foreign
    keys in app.models.messaging stop a row from pointing at another business's data. The
    upserts use INSERT ... ON CONFLICT, so two deliveries racing for the same new contact, or
    the same message, can't fail or create duplicates.

How it is used:
    The lifespan in app.main sets MessageStore(app.state.sessionmaker) as
    app.state.webhook_processor, and app.services.whatsapp_webhook.run_processor calls it after
    the webhook's 200 is sent. Tested on SQLite in tests/test_message_store.py and on Postgres
    in tests/api/test_message_storage.py.

Contents:
    MessageStore: the WebhookProcessor; store(item) saves one message, False if already stored.
    stored_type(message): the StoredMessageType to save for a webhook message.
    text_body(message): the human-readable text of a message, when it has one.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import case, func
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.models.messaging import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from app.schemas.whatsapp_webhook import Message as WebhookMessage
from app.schemas.whatsapp_webhook import MessageType
from app.services.whatsapp_webhook import InboundMessage, LoggingProcessor, StatusUpdate

logger = logging.getLogger(__name__)

_STORED_TYPES = {t.value for t in StoredMessageType}
# A tap on a template's quick-reply button arrives as type "button". It is a reply to something we
# sent, like an interactive button reply, so it is stored as one.
_TYPE_ALIASES = {MessageType.BUTTON: StoredMessageType.INTERACTIVE}


def stored_type(message: WebhookMessage) -> StoredMessageType:
    """The type to store: Meta's type if we store it, otherwise UNSUPPORTED."""
    if message.kind in _TYPE_ALIASES:
        return _TYPE_ALIASES[message.kind]
    if message.type in _STORED_TYPES:
        return StoredMessageType(message.type)
    return StoredMessageType.UNSUPPORTED


def text_body(message: WebhookMessage) -> str | None:
    """The human-readable text of a message, when it has one: the text of a text message, a
    media caption, the title of the button or list row the customer picked, or a reaction's
    emoji. The rest of the content stays in the raw payload."""
    if message.text is not None:
        return message.text.body
    for media in (message.image, message.video, message.document):
        if media is not None and media.caption:
            return media.caption
    if message.interactive:
        for key in ("button_reply", "list_reply"):
            reply = message.interactive.get(key)
            if isinstance(reply, dict) and isinstance(reply.get("title"), str):
                return str(reply["title"])
    if message.button and isinstance(message.button.get("text"), str):
        return str(message.button["text"])
    if message.reaction and isinstance(message.reaction.get("emoji"), str):
        return str(message.reaction["emoji"])
    return None


def _later(new: Any, current: Any) -> ColumnElement[Any]:
    return case((new > current, new), else_=current)


def _earlier(new: Any, current: Any) -> ColumnElement[Any]:
    return case((new < current, new), else_=current)


class MessageStore:
    """WebhookProcessor that stores inbound messages. Statuses are only logged until WIZ-10."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self.sessionmaker = sessionmaker
        self._status_logger = LoggingProcessor()

    async def process_message(self, item: InboundMessage) -> None:
        """Store the message (see store())."""
        await self.store(item)

    async def process_status(self, item: StatusUpdate) -> None:
        """Log the status; storing statuses is WIZ-10."""
        await self._status_logger.process_status(item)

    async def store(self, item: InboundMessage) -> bool:
        """Store one inbound message. Returns False if it was already stored."""
        business_id = item.business.id
        message = item.message
        log_extra = {"business_id": business_id, "wa_message_id": message.id}

        async with self.sessionmaker() as session, session.begin():
            insert = _insert_for(session)
            sent_at = message.timestamp
            profile_name = (
                item.contact.profile.name if item.contact and item.contact.profile else None
            )

            contact = insert(Contact).values(
                business_id=business_id,
                wa_id=message.from_,
                profile_name=profile_name,
                first_seen_at=sent_at,
                last_seen_at=sent_at,
            )
            contact_id = await session.scalar(
                contact.on_conflict_do_update(
                    index_elements=[Contact.business_id, Contact.wa_id],
                    set_={
                        "profile_name": func.coalesce(
                            contact.excluded.profile_name, Contact.profile_name
                        ),
                        "first_seen_at": _earlier(
                            contact.excluded.first_seen_at, Contact.first_seen_at
                        ),
                        "last_seen_at": _later(contact.excluded.last_seen_at, Contact.last_seen_at),
                        "updated_at": func.now(),
                    },
                ).returning(Contact.id)
            )

            conversation = insert(Conversation).values(
                business_id=business_id, contact_id=contact_id, last_message_at=sent_at
            )
            conversation_id = await session.scalar(
                conversation.on_conflict_do_update(
                    index_elements=[Conversation.business_id, Conversation.contact_id],
                    set_={
                        "last_message_at": _later(
                            conversation.excluded.last_message_at, Conversation.last_message_at
                        ),
                        "updated_at": func.now(),
                    },
                ).returning(Conversation.id)
            )

            message_id = await session.scalar(
                insert(Message)
                .values(
                    business_id=business_id,
                    conversation_id=conversation_id,
                    direction=MessageDirection.INBOUND,
                    wa_message_id=message.id,
                    type=stored_type(message),
                    text_body=text_body(message),
                    raw_payload=message.raw,
                    sent_at=sent_at,
                    status=MessageStatus.RECEIVED,
                )
                .on_conflict_do_nothing(index_elements=[Message.wa_message_id])
                .returning(Message.id)
            )

            if message_id is None:
                # Already stored: undo the contact and conversation touches too.
                await session.rollback()
                logger.info("whatsapp message already stored", extra=log_extra)
                return False

        logger.info(
            "whatsapp message stored",
            extra={
                **log_extra,
                "message_type": message.type,
                "conversation_id": str(conversation_id),
            },
        )
        return True


def _insert_for(session: AsyncSession) -> Any:
    """The dialect's INSERT, which has on_conflict_do_update/do_nothing. Postgres in production;
    SQLite in the unit tests."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert
    if dialect == "sqlite":
        return sqlite.insert
    raise RuntimeError(f"MessageStore needs Postgres or SQLite, not {dialect}")
