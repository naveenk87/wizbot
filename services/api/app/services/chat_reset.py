"""RESET CHAT: a customer deletes everything we hold about them and starts again (WIZ-50).

Purpose:
    A WhatsApp text message whose body is exactly RESET CHAT (uppercase, one space, spaces and
    full stops around it ignored) deletes that customer's data for the business it was sent
    to, and they are treated as a brand-new customer from their next message. The command
    itself is never stored, never queued for an auto-reply and never answered by the AI.

    ChatResetter.reset(), in one transaction: lock the contact row, delete the media files the
    contact's messages point at (a failed file delete is logged by media id and does not stop
    the reset), then delete the contact. ON DELETE CASCADE removes the conversation (with its
    WIZ-43 history cutoff and auto-reply pause), messages, status events, media rows, reply
    jobs (WIZ-40), customer summary (WIZ-38), guest details (WIZ-75), stage and stage history
    (WIZ-39) and the last availability check (WIZ-47/49). After commit it sends
    CONFIRMATION_TEXT through SendService.send_unstored_text, which saves nothing, so the next
    message still gets the first-reply welcome line (WIZ-42). It is sent whatever the
    auto-reply switches say, since it answers a command, not a question. A failed send is
    logged and the reset stands.

    Kept on purpose (Naveen, 2026-12-08): the webhook call log (webhook_events, WIZ-24) and
    the admin's LLM call log and knowledge_questions (WIZ-41), which expire on their own
    retention. Logs here carry ids only, never message text.

    An auto-reply already queued for the contact loses its job row with the contact; the
    ReplyWorker treats a vanished job as nothing to do, and a send for a vanished
    conversation fails with ConversationNotFound before anything is sent.

    A repeated delivery of the same command (Meta retries) must not wipe a chat the customer
    has started since: the command is ignored when it was sent before the contact's
    first_seen_at, and a short in-memory list of handled wamids stops a second confirmation.

How it is used:
    app.main builds a ChatResetter when CHAT_RESET_ENABLED (default true) and passes it to
    MessageStore, whose _store() calls reset() instead of storing when is_reset_command()
    matches. Tested in tests/test_chat_reset.py (SQLite) and tests/api/test_chat_reset.py
    (Postgres).

Contents:
    RESET_COMMAND, CONFIRMATION_TEXT: the command and the reply.
    is_reset_command(message): whether a webhook message is the command.
    ConfirmationSender: what sends the confirmation (SendService).
    ChatResetter: reset(business_id, wa_id, wa_message_id, sent_at).
"""

from __future__ import annotations

import logging
import string
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.messaging import Contact, Conversation, Media, Message
from app.schemas.whatsapp_webhook import Message as WebhookMessage
from app.schemas.whatsapp_webhook import MessageType
from app.services.media import MediaStorage

logger = logging.getLogger(__name__)

RESET_COMMAND = "RESET CHAT"
CONFIRMATION_TEXT = "Data wiped. You will be considered as a new customer from now."
_TRIM = string.whitespace + "."
# How many handled command wamids to remember, to skip a repeated delivery's confirmation.
_REMEMBERED = 1000


def is_reset_command(message: WebhookMessage) -> bool:
    """True for a text message that says exactly RESET CHAT, ignoring surrounding spaces and
    full stops. Case matters, and other words or other message types never match."""
    if message.type != MessageType.TEXT or message.text is None:
        return False
    return message.text.body.strip(_TRIM) == RESET_COMMAND


class ConfirmationSender(Protocol):
    """Sends a text without storing it (SendService.send_unstored_text)."""

    async def send_unstored_text(self, business_id: str, wa_id: str, text: str) -> str:
        """Send `text` to `wa_id`; return Meta's wamid."""
        ...


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class ChatResetter:
    """Deletes one customer's data for one business, then confirms to them."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        sender: ConfirmationSender | None,
        storage: MediaStorage | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.sender = sender
        self.storage = storage
        self._handled: OrderedDict[str, None] = OrderedDict()

    async def reset(
        self, business_id: str, wa_id: str, *, wa_message_id: str, sent_at: datetime
    ) -> bool:
        """Delete the contact's data and send the confirmation. Returns False when the command
        was a repeat and nothing was done."""
        log_extra = {"business_id": business_id, "wa_message_id": wa_message_id}
        if wa_message_id in self._handled:
            logger.info("chat reset already handled", extra=log_extra)
            return False

        async with self.sessionmaker() as session, session.begin():
            contact = (
                await session.execute(
                    select(Contact)
                    .where(Contact.business_id == business_id, Contact.wa_id == wa_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if contact is not None and _utc(contact.first_seen_at) > _utc(sent_at):
                # The customer has written since this command: a late repeat, not a new reset.
                logger.info("chat reset ignored: older than the contact", extra=log_extra)
                self._remember(wa_message_id)
                return False
            deleted_media = 0
            if contact is not None:
                log_extra["contact_id"] = str(contact.id)
                deleted_media = await self._delete_files(session, business_id, contact.id)
                await session.execute(
                    delete(Contact).where(
                        Contact.business_id == business_id, Contact.id == contact.id
                    )
                )
        self._remember(wa_message_id)
        logger.info(
            "chat reset",
            extra={**log_extra, "had_data": contact is not None, "media_files": deleted_media},
        )
        await self._confirm(business_id, wa_id, log_extra)
        return True

    async def _delete_files(
        self, session: AsyncSession, business_id: str, contact_id: object
    ) -> int:
        """Delete the stored files of the contact's media; returns how many were removed."""
        rows = (
            await session.execute(
                select(Media.id, Media.storage_path)
                .join(
                    Message,
                    (Message.business_id == Media.business_id) & (Message.id == Media.message_id),
                )
                .join(
                    Conversation,
                    (Conversation.business_id == Message.business_id)
                    & (Conversation.id == Message.conversation_id),
                )
                .where(
                    Media.business_id == business_id,
                    Conversation.contact_id == contact_id,
                    Media.storage_path.is_not(None),
                )
            )
        ).all()
        if self.storage is None:
            return 0
        removed = 0
        for media_id, path in rows:
            try:
                await self.storage.delete(str(path))
                removed += 1
            except Exception:
                logger.warning(
                    "chat reset could not delete a media file",
                    extra={"business_id": business_id, "media_id": str(media_id)},
                    exc_info=True,
                )
        return removed

    async def _confirm(self, business_id: str, wa_id: str, log_extra: dict[str, str]) -> None:
        if self.sender is None:
            logger.warning("chat reset confirmation not sent: no sender", extra=log_extra)
            return
        try:
            await self.sender.send_unstored_text(business_id, wa_id, CONFIRMATION_TEXT)
        except Exception as exc:
            logger.warning(
                "chat reset confirmation not sent",
                extra={**log_extra, "error": type(exc).__name__},
            )

    def _remember(self, wa_message_id: str) -> None:
        self._handled[wa_message_id] = None
        while len(self._handled) > _REMEMBERED:
            self._handled.popitem(last=False)
