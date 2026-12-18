"""Sends WhatsApp text messages through the Graph API, saving each one first (WIZ-12, WIZ-28).

Purpose:
    The one way WizBot sends a message to a customer. SendService.send_text():

    1. Checks the conversation belongs to the business and that the customer wrote within
       WHATSAPP_SERVICE_WINDOW_HOURS (WhatsApp's 24-hour customer service window). Outside it,
       free-form text is refused (OutsideServiceWindow) and nothing is stored or sent;
       template messages are a later task.
    2. Saves the outbound message with its text, status "pending" and no wa_message_id, and
       moves the conversation's last_message_at, in one transaction (save first, WIZ-28). So
       the Chats page shows what we tried to send even if the call never comes back.
    3. Calls POST /{phone_number_id}/messages with the business's access token, outside any
       transaction. 429, 5xx, a few transient Meta error codes and connection failures (the
       request never left) are retried with exponential backoff, up to WHATSAPP_SEND_ATTEMPTS.
       A read timeout is not retried: Meta may have sent it, and a retry could send it twice.
    4. Success: stores the returned wamid and moves the row to "sent", so later status
       webhooks (MessageStore.apply_status) update the same row. Failure: the row becomes
       "failed" with Meta's error code and message, and SendFailed is raised.

    The access token only ever goes into the Authorization header: it is never logged, stored
    or put in an exception. Logs carry ids and statuses, never the message text.

How it is used:
    app.main builds one SendService in the lifespan (app.state.send_service) on the shared
    httpx client, and passes it to the auto-reply worker as its ReplySender (send_reply).
    POST /v1/conversations/{id}/messages (app.api.conversations) calls send_text. Tested in
    tests/test_whatsapp_send.py with the Graph API mocked (tests/support/graph.py).

Contents:
    MAX_TEXT_LENGTH: WhatsApp's limit for a text message body.
    PhoneNumberProvider, SettingsPhoneNumberProvider: which phone number a business sends from.
    GraphSendError, GraphSendClient: one Graph API call and its error.
    SentMessage, ConversationNotFound, OutsideServiceWindow, WhatsAppNotConfigured,
        InvalidText, SendFailed: results and errors of a send.
    SendService: send_text(business_id, conversation_id, text), send_reply(reply),
        send_unstored_text(business_id, wa_id, text) for the RESET CHAT confirmation (WIZ-50).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.messaging import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from app.schemas.conversations import utc
from app.services.auto_reply import OutgoingReply
from app.services.handoff import remember_own_send
from app.services.media import AccessTokenProvider

logger = logging.getLogger(__name__)

MAX_TEXT_LENGTH = 4096
# Meta error codes that mean "try again later" even when the HTTP status is 400: API
# unavailable (2), app or account rate limits (4, 80007, 130429) and service unavailable
# (131016).
TRANSIENT_ERROR_CODES = frozenset({2, 4, 80007, 130429, 131016})
ERROR_TITLE_LENGTH = 512


def _now() -> datetime:
    return datetime.now(UTC)


# ----- Which number a business sends from -----


class PhoneNumberProvider(Protocol):
    """Gives the WhatsApp phone_number_id a business sends from, or None if it has none."""

    async def phone_number_id_for(self, business_id: str) -> str | None:
        """The business's phone_number_id, or None."""
        ...


@dataclass(frozen=True)
class SettingsPhoneNumberProvider:
    """WHATSAPP_PHONE_NUMBER_ID for WHATSAPP_BUSINESS_ID, until connecting WhatsApp (WIZ-3)
    stores numbers per business and swaps in a database-backed provider."""

    numbers: dict[str, str]

    @classmethod
    def from_settings(cls, settings: Settings) -> SettingsPhoneNumberProvider:
        """Map WHATSAPP_BUSINESS_ID to WHATSAPP_PHONE_NUMBER_ID, if one is set."""
        numbers = {}
        if settings.whatsapp_phone_number_id:
            numbers[settings.whatsapp_business_id] = settings.whatsapp_phone_number_id
        return cls(numbers=numbers)

    async def phone_number_id_for(self, business_id: str) -> str | None:
        """The configured number for this business, or None."""
        return self.numbers.get(business_id)


# ----- One Graph API call -----


class GraphSendError(Exception):
    """A Graph API send that failed. transient means trying again may work."""

    def __init__(
        self,
        title: str,
        *,
        status_code: int | None = None,
        code: int | None = None,
        transient: bool = False,
    ) -> None:
        super().__init__(title)
        self.title = title[:ERROR_TITLE_LENGTH]
        self.status_code = status_code
        self.code = code
        self.transient = transient


class GraphSendClient:
    """Posts one message to the Graph API and returns Meta's message id (wamid)."""

    def __init__(
        self, http: httpx.AsyncClient, *, base_url: str, api_version: str, timeout: float
    ) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.timeout = timeout

    async def send(self, phone_number_id: str, token: str, payload: dict[str, Any]) -> str:
        """Send `payload` from `phone_number_id`; return the wamid or raise GraphSendError."""
        url = f"{self.base_url}/{self.api_version}/{phone_number_id}/messages"
        try:
            response = await self.http.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=self.timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never reached Meta, so trying again can't send it twice.
            raise GraphSendError(
                f"Could not reach WhatsApp ({type(exc).__name__})", transient=True
            ) from None
        except httpx.TransportError as exc:
            raise GraphSendError(
                f"No answer from WhatsApp ({type(exc).__name__}); the message may have been sent"
            ) from None
        if response.is_success:
            try:
                wamid = response.json()["messages"][0]["id"]
            except (ValueError, KeyError, IndexError, TypeError):
                wamid = None
            if not isinstance(wamid, str) or not wamid:
                raise GraphSendError(
                    "WhatsApp accepted the message but returned no message id",
                    status_code=response.status_code,
                )
            return wamid
        code, title = _graph_error(response)
        transient = (
            response.status_code == 429
            or response.status_code >= 500
            or code in TRANSIENT_ERROR_CODES
        )
        raise GraphSendError(
            title, status_code=response.status_code, code=code, transient=transient
        )


def _graph_error(response: httpx.Response) -> tuple[int | None, str]:
    """Meta's error code and a readable title (message, plus error_data.details when given)."""
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    if not isinstance(error, dict):
        error = {}
    code = error.get("code") if isinstance(error.get("code"), int) else None
    title = str(error.get("message") or f"WhatsApp returned HTTP {response.status_code}")
    details = (
        (error.get("error_data") or {}).get("details")
        if isinstance(error.get("error_data"), dict)
        else None
    )
    if isinstance(details, str) and details and details not in title:
        title = f"{title}: {details}"
    return code, title


# ----- Results and errors of a send -----


@dataclass(frozen=True)
class SentMessage:
    """A message WhatsApp accepted: our stored id and Meta's wamid."""

    message_id: uuid.UUID
    wa_message_id: str


class ConversationNotFound(LookupError):
    """No such conversation for the business."""


class InvalidText(ValueError):
    """The text is empty or longer than WhatsApp allows."""


class WhatsAppNotConfigured(RuntimeError):
    """The business has no phone number or access token to send with."""


class OutsideServiceWindow(Exception):
    """The customer last wrote more than the service window ago (or never), so WhatsApp only
    allows a template message."""

    def __init__(self, last_inbound_at: datetime | None, window_hours: float) -> None:
        self.last_inbound_at = last_inbound_at
        self.window_hours = window_hours
        hours = f"{window_hours:g}"
        if last_inbound_at is None:
            message = "The customer has never messaged this number"
        else:
            message = (
                f"The customer's last message was at {last_inbound_at.isoformat()}, "
                f"more than {hours} hours ago"
            )
        super().__init__(
            f"{message}. WhatsApp only allows free-form replies within {hours} hours of the "
            "customer's last message; outside it a template message is needed."
        )


class SendFailed(Exception):
    """The Graph API refused the message, or it could not be sent after retries. The outbound
    row is kept with status failed and this error."""

    def __init__(self, message_id: uuid.UUID, error: GraphSendError) -> None:
        self.message_id = message_id
        self.code = error.code
        self.title = error.title
        self.status_code = error.status_code
        code = f" (code {error.code})" if error.code is not None else ""
        super().__init__(f"WhatsApp did not send message {message_id}{code}: {error.title}")


# ----- The service -----


class SendService:
    """Sends text messages: save first, check the window, call the Graph API, record the answer.

    Also the auto-reply worker's ReplySender (app.services.auto_reply), through send_reply.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        graph: GraphSendClient,
        *,
        tokens: AccessTokenProvider,
        numbers: PhoneNumberProvider,
        attempts: int = 3,
        backoff_seconds: float = 1.0,
        window_hours: float = 24.0,
        clock: Callable[[], datetime] = _now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.graph = graph
        self.tokens = tokens
        self.numbers = numbers
        self.attempts = max(1, attempts)
        self.backoff_seconds = backoff_seconds
        self.window_hours = window_hours
        self.clock = clock
        self.sleep = sleep

    async def send_reply(self, reply: OutgoingReply) -> uuid.UUID:
        """ReplySender for auto-replies: send the reply's text, return the outbound id."""
        sent = await self.send_text(reply.business_id, reply.conversation_id, reply.text)
        return sent.message_id

    async def send_text(
        self, business_id: str, conversation_id: uuid.UUID, text: str
    ) -> SentMessage:
        """Send `text` to the conversation's customer and return the stored message.

        Raises InvalidText, ConversationNotFound, OutsideServiceWindow or WhatsAppNotConfigured
        before anything is stored or sent, and SendFailed after the row is marked failed.
        """
        if not text.strip():
            raise InvalidText("The message text is empty")
        if len(text) > MAX_TEXT_LENGTH:
            raise InvalidText(f"The message text is longer than {MAX_TEXT_LENGTH} characters")
        log_extra: dict[str, Any] = {
            "business_id": business_id,
            "conversation_id": str(conversation_id),
        }

        message_id, phone_number_id, token, payload = await self._save_pending(
            business_id, conversation_id, text
        )
        log_extra["message_id"] = str(message_id)
        logger.info("whatsapp send started", extra=log_extra)

        try:
            wamid = await self._call_with_retries(phone_number_id, token, payload, log_extra)
        except GraphSendError as exc:
            await self._mark_failed(message_id, exc)
            logger.warning(
                "whatsapp send failed",
                extra={**log_extra, "error_code": exc.code, "http_status": exc.status_code},
            )
            raise SendFailed(message_id, exc) from None

        async with self.sessionmaker() as session, session.begin():
            await session.execute(
                update(Message)
                .where(Message.id == message_id)
                .values(
                    wa_message_id=wamid,
                    status=case(
                        (Message.status == MessageStatus.PENDING, MessageStatus.SENT),
                        else_=Message.status,
                    ),
                )
            )
        logger.info("whatsapp send accepted", extra={**log_extra, "wa_message_id": wamid})
        return SentMessage(message_id=message_id, wa_message_id=wamid)

    async def send_unstored_text(self, business_id: str, wa_id: str, text: str) -> str:
        """Send `text` to `wa_id` without saving it anywhere, and return Meta's wamid (WIZ-50).

        Only for the RESET CHAT confirmation: the customer's data has just been deleted, and a
        stored outbound message would make their next message look like a returning chat (no
        welcome line). Its status webhooks then match no message and are ignored. The caller
        must only use it in reply to a message the customer just sent, so the service window
        is open. Raises InvalidText, WhatsAppNotConfigured or GraphSendError.
        """
        if not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise InvalidText("The message text is empty or too long")
        phone_number_id = await self.numbers.phone_number_id_for(business_id)
        token = await self.tokens.token_for(business_id)
        if not phone_number_id or not token:
            raise WhatsAppNotConfigured(
                "WhatsApp is not connected for this business: set WHATSAPP_PHONE_NUMBER_ID "
                "and WHATSAPP_ACCESS_TOKEN"
            )
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": wa_id,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        log_extra: dict[str, Any] = {"business_id": business_id, "unstored": True}
        wamid = await self._call_with_retries(phone_number_id, token, payload, log_extra)
        # WIZ-77: no messages row knows this wamid, so its statuses must not look like a
        # team member's reply.
        remember_own_send(wamid)
        logger.info("whatsapp send accepted", extra={**log_extra, "wa_message_id": wamid})
        return wamid

    async def _save_pending(
        self, business_id: str, conversation_id: uuid.UUID, text: str
    ) -> tuple[uuid.UUID, str, str, dict[str, Any]]:
        """Check the conversation, the window and the configuration, then insert the pending
        outbound message and move last_message_at, in one transaction."""
        now = self.clock()
        async with self.sessionmaker() as session, session.begin():
            row = (
                await session.execute(
                    select(Conversation, Contact)
                    .join(
                        Contact,
                        (Contact.business_id == Conversation.business_id)
                        & (Contact.id == Conversation.contact_id),
                    )
                    .where(
                        Conversation.business_id == business_id,
                        Conversation.id == conversation_id,
                    )
                )
            ).first()
            if row is None:
                raise ConversationNotFound(str(conversation_id))
            conversation, contact = row

            last_inbound = await session.scalar(
                select(func.max(Message.sent_at)).where(
                    Message.business_id == business_id,
                    Message.conversation_id == conversation_id,
                    Message.direction == MessageDirection.INBOUND,
                )
            )
            last_inbound_at = utc(last_inbound) if last_inbound is not None else None
            if last_inbound_at is None or now - last_inbound_at > timedelta(
                hours=self.window_hours
            ):
                raise OutsideServiceWindow(last_inbound_at, self.window_hours)

            phone_number_id = await self.numbers.phone_number_id_for(business_id)
            token = await self.tokens.token_for(business_id)
            if not phone_number_id or not token:
                raise WhatsAppNotConfigured(
                    "WhatsApp is not connected for this business: set WHATSAPP_PHONE_NUMBER_ID "
                    "and WHATSAPP_ACCESS_TOKEN"
                )

            payload: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": contact.wa_id,
                "type": "text",
                "text": {"preview_url": False, "body": text},
            }
            message = Message(
                business_id=business_id,
                conversation_id=conversation_id,
                direction=MessageDirection.OUTBOUND,
                wa_message_id=None,
                type=StoredMessageType.TEXT,
                text_body=text,
                raw_payload=payload,
                sent_at=now,
                status=MessageStatus.PENDING,
            )
            session.add(message)
            if utc(conversation.last_message_at) < now:
                conversation.last_message_at = now
            await session.flush()
            return message.id, phone_number_id, token, payload

    async def _call_with_retries(
        self,
        phone_number_id: str,
        token: str,
        payload: dict[str, Any],
        log_extra: dict[str, Any],
    ) -> str:
        """The Graph API call, retried with backoff while the error is transient."""
        for attempt in range(1, self.attempts + 1):
            try:
                return await self.graph.send(phone_number_id, token, payload)
            except GraphSendError as exc:
                if not exc.transient or attempt == self.attempts:
                    raise
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                logger.info(
                    "whatsapp send retry",
                    extra={
                        **log_extra,
                        "attempt": attempt,
                        "http_status": exc.status_code,
                        "error_code": exc.code,
                        "retry_in_seconds": delay,
                    },
                )
                await self.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _mark_failed(self, message_id: uuid.UUID, error: GraphSendError) -> None:
        """Keep the row, with status failed and Meta's error."""
        async with self.sessionmaker() as session, session.begin():
            await session.execute(
                update(Message)
                .where(Message.id == message_id, Message.status == MessageStatus.PENDING)
                .values(
                    status=MessageStatus.FAILED,
                    status_updated_at=self.clock(),
                    error_code=error.code,
                    error_title=error.title,
                )
            )
