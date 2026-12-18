"""Stores inbound WhatsApp messages, their media and our sent messages' statuses (WIZ-9, WIZ-10).

Purpose:
    For each message, in one transaction: upsert the contact, find or create the conversation,
    and insert the message. The insert skips a wa_message_id that is already stored, and then
    the whole transaction is rolled back, so a repeated delivery changes nothing at all. Every
    read and write is keyed by the business the webhook resolved, and the composite foreign
    keys in app.models.messaging stop a row from pointing at another business's data. The
    upserts use INSERT ... ON CONFLICT, so two deliveries racing for the same new contact, or
    the same message, can't fail or create duplicates.

    Media messages (image, audio, video, document, sticker) also get a pending media row in the
    same transaction. Once the message is committed, the MediaDownloader fetches the file, so a
    failed download never loses the message. With auto-replies enabled (WIZ-40) each new
    message also gets its reply_jobs row in that transaction (app.services.auto_reply), so a
    repeated delivery, rolled back above, never queues a second reply. With a ChatResetter
    (WIZ-50) a RESET CHAT text is not stored at all: it deletes the customer's data instead
    (app.services.chat_reset).

    Statuses (WIZ-10) move a message's current status forward only: sent < delivered < read,
    with failed ranked alongside read, so neither replaces the other and nothing replaces
    either. Every status is kept in message_status_events, once per (message, status), whether
    or not it moved the message; one that arrives after a later status has applied = false.
    Our sent messages are saved "pending" before the Graph API call (app.services.whatsapp_send)
    and get their wamid from its answer; a status that beats that answer waits briefly for it
    (status_match_wait_seconds) instead of being dropped.

    WIZ-77: a message a team member typed in the WhatsApp Business app arrives as an echo
    (smb_message_echoes). It pauses the customer's chat (reason team_replied, which also skips
    queued reply jobs, app.services.handoff) and is stored as an outbound message, so Chats and
    the chat history show it. With team_reply_on_unknown_status, a status for a wamid we never
    sent (after the wait above) is taken as a team reply too. Our own sends never count: their
    wamids are stored, or remembered by app.services.handoff when they have no row.

How it is used:
    The lifespan in app.main sets MessageStore(app.state.sessionmaker, media=MediaDownloader(...))
    as app.state.webhook_processor, and app.services.whatsapp_webhook.run_processor calls it
    after the webhook's 200 is sent. Tested on SQLite in tests/test_message_store.py,
    tests/test_message_status.py and tests/test_media.py, and on Postgres in
    tests/api/test_message_storage.py and tests/api/test_status_and_media.py.

Contents:
    MessageStore: the WebhookProcessor; store(item) saves one message, False if already stored;
        apply_status(item) records a status and moves the message forward; process_echo(item)
        pauses the chat for a team reply and stores it (WIZ-77).
    STATUS_RANK, statuses_before(status): the forward-only ordering of statuses.
    media_content(message, stored): the media object of a media message, if it has one.
    stored_type(message): the StoredMessageType to save for a webhook message.
    text_body(message): the human-readable text of a message, when it has one.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.models.messaging import (
    MEDIA_MESSAGE_TYPES,
    Contact,
    Conversation,
    DeliveryStatus,
    Media,
    MediaStatus,
    Message,
    MessageDirection,
    MessageStatus,
    MessageStatusEvent,
    StoredMessageType,
)
from app.schemas.whatsapp_webhook import MediaContent, MessageType
from app.schemas.whatsapp_webhook import Message as WebhookMessage
from app.services.auto_reply import AutoReplyConfig, queue_reply_job
from app.services.chat_reset import ChatResetter, is_reset_command
from app.services.handoff import is_own_send, pause_for_team_reply
from app.services.media import MediaDownloader
from app.services.whatsapp_webhook import InboundMessage, MessageEcho, StatusUpdate

logger = logging.getLogger(__name__)

# Echo types that change an earlier message rather than send one: they pause, but aren't stored.
_ECHO_CHANGE_TYPES = ("revoke", "edit")
# How often a status for an unknown wamid looks again while a send is in flight.
STATUS_POLL_SECONDS = 0.25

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


# How far along each status is. A status only replaces one with a lower rank. failed shares
# read's rank: a message that was read can't then fail, and a failed one is never delivered.
STATUS_RANK = {
    # Saved before the Graph API call; any status WhatsApp reports moves it on.
    MessageStatus.PENDING: 0,
    MessageStatus.SENT: 1,
    MessageStatus.DELIVERED: 2,
    MessageStatus.READ: 3,
    MessageStatus.FAILED: 3,
}


def statuses_before(status: DeliveryStatus) -> list[MessageStatus]:
    """The current statuses that `status` may replace."""
    rank = STATUS_RANK[MessageStatus(status.value)]
    return [s for s, r in STATUS_RANK.items() if r < rank]


def media_content(message: WebhookMessage, stored: StoredMessageType) -> MediaContent | None:
    """The media object of an image, audio, video, document or sticker message."""
    if stored not in MEDIA_MESSAGE_TYPES:
        return None
    content = getattr(message, stored.value, None)
    return content if isinstance(content, MediaContent) and content.id else None


def _later(new: Any, current: Any) -> ColumnElement[Any]:
    return case((new > current, new), else_=current)


def _earlier(new: Any, current: Any) -> ColumnElement[Any]:
    return case((new < current, new), else_=current)


class MessageStore:
    """WebhookProcessor that stores inbound messages and their media, and applies statuses.

    Without a media downloader, media messages still get their pending media row. With an
    enabled auto_reply config (WIZ-40), every new inbound message also gets a reply job in
    the same transaction; with none, or AUTO_REPLY_ENABLED=false, no jobs are made.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        media: MediaDownloader | None = None,
        auto_reply: AutoReplyConfig | None = None,
        chat_reset: ChatResetter | None = None,
        status_match_wait_seconds: float = 0.0,
        team_reply_on_unknown_status: bool = False,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.media = media
        self.auto_reply = auto_reply
        self.chat_reset = chat_reset
        self.status_match_wait_seconds = status_match_wait_seconds
        self.team_reply_on_unknown_status = team_reply_on_unknown_status
        self.sleep = sleep

    async def process_message(self, item: InboundMessage) -> None:
        """Store the message, then download its media when it has any."""
        message_id = await self._store(item)
        if message_id is not None and self.media is not None:
            await self.media.fetch_for_message(message_id)

    async def process_status(self, item: StatusUpdate) -> None:
        """Record the status and move the message forward (see apply_status())."""
        await self.apply_status(item)

    async def process_echo(self, item: MessageEcho) -> None:
        """A team member wrote to the customer from the WhatsApp Business app (WIZ-77): pause
        the chat (team_replied) and store the message as outbound, in one transaction. A
        repeated delivery, or an echo of one of our own sends, changes nothing."""
        echo = item.message
        business_id = item.business.id
        log_extra = {"business_id": business_id, "wa_message_id": echo.id}
        if not echo.to or is_own_send(echo.id):
            return
        async with self.sessionmaker() as session, session.begin():
            known = await session.scalar(
                select(Message.id).where(Message.wa_message_id == echo.id).limit(1)
            )
            if known is not None:
                logger.info("whatsapp message echo already known", extra=log_extra)
                return
            conversation_id = await pause_for_team_reply(
                session, business_id, echo.to, echo.timestamp, source="echo"
            )
            if conversation_id is None or echo.type in _ECHO_CHANGE_TYPES:
                return
            insert = _insert_for(session)
            stored = await session.scalar(
                insert(Message)
                .values(
                    business_id=business_id,
                    conversation_id=conversation_id,
                    direction=MessageDirection.OUTBOUND,
                    wa_message_id=echo.id,
                    type=stored_type(echo),
                    text_body=text_body(echo),
                    raw_payload=echo.raw,
                    sent_at=echo.timestamp,
                    status=MessageStatus.SENT,
                )
                .on_conflict_do_nothing(index_elements=[Message.wa_message_id])
                .returning(Message.id)
            )
            if stored is not None:
                await session.execute(
                    update(Conversation)
                    .where(
                        Conversation.business_id == business_id,
                        Conversation.id == conversation_id,
                    )
                    .values(
                        last_message_at=_later(echo.timestamp, Conversation.last_message_at),
                        updated_at=func.now(),
                    )
                )
        logger.info(
            "whatsapp message echo stored",
            extra={**log_extra, "message_type": echo.type, "conversation_id": str(conversation_id)},
        )

    async def store(self, item: InboundMessage) -> bool:
        """Store one inbound message. Returns False if it was already stored."""
        return await self._store(item) is not None

    async def _store(self, item: InboundMessage) -> uuid.UUID | None:
        """Store one inbound message; returns its id, or None if it was already stored."""
        business_id = item.business.id
        message = item.message
        log_extra = {"business_id": business_id, "wa_message_id": message.id}

        if self.chat_reset is not None and is_reset_command(message):
            # RESET CHAT (WIZ-50): wipe the customer's data; the command itself is never stored.
            await self.chat_reset.reset(
                business_id, message.from_, wa_message_id=message.id, sent_at=message.timestamp
            )
            return None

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

            message_type = stored_type(message)
            message_id: uuid.UUID | None = await session.scalar(
                insert(Message)
                .values(
                    business_id=business_id,
                    conversation_id=conversation_id,
                    direction=MessageDirection.INBOUND,
                    wa_message_id=message.id,
                    type=message_type,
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
                return None

            media = media_content(message, message_type)
            if media is not None:
                session.add(
                    Media(
                        business_id=business_id,
                        message_id=message_id,
                        wa_media_id=media.id,
                        mime_type=media.mime_type,
                        filename=media.filename,
                        status=MediaStatus.PENDING,
                        attempts=0,
                    )
                )

            if self.auto_reply is not None and self.auto_reply.enabled:
                queue_reply_job(
                    session,
                    business_id=business_id,
                    conversation_id=conversation_id,
                    contact_id=contact_id,
                    message_id=message_id,
                    config=self.auto_reply,
                )

        logger.info(
            "whatsapp message stored",
            extra={
                **log_extra,
                "message_type": message.type,
                "conversation_id": str(conversation_id),
            },
        )
        return message_id

    async def apply_status(self, item: StatusUpdate) -> bool:
        """Record one status and move the message forward if it's further along.

        Returns True if the status was recorded, False if it was ignored: a repeat, a status we
        don't know, or a message we don't have.
        """
        status = item.status
        business_id = item.business.id
        log_extra = {
            "business_id": business_id,
            "wa_message_id": status.id,
            "status": status.status,
        }
        try:
            new_status = DeliveryStatus(status.status)
        except ValueError:
            logger.warning("ignoring unknown whatsapp status", extra=log_extra)
            return False
        error = status.errors[0] if status.errors else None
        await self._wait_for_send(business_id, status.id)

        async with self.sessionmaker() as session, session.begin():
            message_id = await session.scalar(
                select(Message.id).where(
                    Message.business_id == business_id,
                    Message.wa_message_id == status.id,
                    Message.direction == MessageDirection.OUTBOUND,
                )
            )
            if message_id is None:
                logger.warning("ignoring status for unknown whatsapp message", extra=log_extra)
                if self.team_reply_on_unknown_status and not is_own_send(status.id):
                    # WIZ-77: not one of ours, so a team member sent it from the WhatsApp
                    # Business app. Committed when the block ends.
                    await pause_for_team_reply(
                        session,
                        business_id,
                        status.recipient_id,
                        status.timestamp,
                        source="unknown_status",
                    )
                return False

            insert = _insert_for(session)
            event_id = await session.scalar(
                insert(MessageStatusEvent)
                .values(
                    id=uuid.uuid4(),
                    business_id=business_id,
                    message_id=message_id,
                    status=new_status,
                    occurred_at=status.timestamp,
                    applied=False,
                    error_code=error.code if error else None,
                    error_title=error.title if error else None,
                    error_message=error.message if error else None,
                    raw_payload=status.model_dump(mode="json", exclude_none=True),
                )
                .on_conflict_do_nothing(
                    index_elements=[MessageStatusEvent.message_id, MessageStatusEvent.status]
                )
                .returning(MessageStatusEvent.id)
            )
            if event_id is None:
                logger.info("ignoring repeated whatsapp status", extra=log_extra)
                return False

            values: dict[str, Any] = {"status": new_status, "status_updated_at": status.timestamp}
            if new_status == DeliveryStatus.FAILED:
                values |= {
                    "error_code": error.code if error else None,
                    "error_title": error.title if error else None,
                }
            # The WHERE makes the forward-only rule atomic: two statuses racing for one message
            # can't move it backwards. A message stored as already "sent" (by the send API) takes
            # its first "sent" status too, for the timestamp.
            moved = await session.execute(
                update(Message)
                .where(
                    Message.id == message_id,
                    or_(
                        Message.status.in_(statuses_before(new_status)),
                        and_(Message.status == new_status, Message.status_updated_at.is_(None)),
                    ),
                )
                .values(**values)
            )
            applied = bool(moved.rowcount)  # type: ignore[attr-defined]
            if applied:
                await session.execute(
                    update(MessageStatusEvent)
                    .where(MessageStatusEvent.id == event_id)
                    .values(applied=True)
                )

        logger.info(
            "whatsapp status recorded" if applied else "whatsapp status recorded out of order",
            extra={**log_extra, "applied": applied},
        )
        return True

    async def _wait_for_send(self, business_id: str, wa_message_id: str) -> None:
        """Give an in-flight send time to save its wamid (WIZ-28's status race).

        The send service saves a pending row, calls the Graph API and only then stores the wamid
        it got back, so a quick "sent" webhook can arrive first. When the wamid is unknown and
        the business has a pending send, look again every STATUS_POLL_SECONDS for up to
        status_match_wait_seconds. With no send in flight it returns at once.
        """
        if self.status_match_wait_seconds <= 0:
            return
        waited = 0.0
        while True:
            async with self.sessionmaker() as session:
                known = await session.scalar(
                    select(Message.id).where(
                        Message.business_id == business_id,
                        Message.wa_message_id == wa_message_id,
                    )
                )
                if known is not None:
                    return
                in_flight = await session.scalar(
                    select(Message.id)
                    .where(
                        Message.business_id == business_id,
                        Message.direction == MessageDirection.OUTBOUND,
                        Message.status == MessageStatus.PENDING,
                        Message.wa_message_id.is_(None),
                    )
                    .limit(1)
                )
            if in_flight is None or waited >= self.status_match_wait_seconds:
                return
            await self.sleep(STATUS_POLL_SECONDS)
            waited += STATUS_POLL_SECONDS


def _insert_for(session: AsyncSession) -> Any:
    """The dialect's INSERT, which has on_conflict_do_update/do_nothing. Postgres in production;
    SQLite in the unit tests."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert
    if dialect == "sqlite":
        return sqlite.insert
    raise RuntimeError(f"MessageStore needs Postgres or SQLite, not {dialect}")
