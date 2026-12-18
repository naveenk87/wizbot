"""WhatsApp webhook logic: signature and verify-token checks, business lookup, and routing.

Purpose:
    The HTTP layer (app.api.whatsapp) stays thin. It calls into here so storage (WIZ-9), status
    and media handling (WIZ-10) and the real business lookup (WIZ-3) can replace the defaults
    below without touching the endpoint.

How it is used:
    app.api.whatsapp calls the two checks and route_payload(), then run_processor() as a
    background task. app.main puts a BusinessResolver and a WebhookProcessor on app.state, and
    tests pass fakes to create_app(). Tested in tests/test_whatsapp_webhook.py.

Contents:
    signature_is_valid(app_secret, body, header): check X-Hub-Signature-256 in constant time.
    verify_token_matches(configured, received): check the GET handshake's verify token.
    Business, BusinessResolver, SettingsBusinessResolver: map a phone_number_id to a business.
    InboundMessage, StatusUpdate, MessageEcho, RoutedDelivery: one delivery split into
        per-business items (MessageEcho, WIZ-77: a message the business sent from the WhatsApp
        Business app, field smb_message_echoes).
    WebhookProcessor, LoggingProcessor: the background work for each item, and a logging default.
    route_payload(payload, resolver): split a delivery into messages and statuses.
    run_processor(processor, routed): process each item, so one failure doesn't stop the rest;
    returns the failures.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass, field
from typing import Protocol

from app.config import Settings
from app.schemas.whatsapp_webhook import Contact, Message, Metadata, Status, WebhookPayload

logger = logging.getLogger(__name__)

SIGNATURE_PREFIX = "sha256="
# The webhook fields we act on: customer messages and statuses, and messages the business sent
# from the WhatsApp Business app (WIZ-77, numbers on both the app and the Cloud API).
ROUTED_FIELDS = ("messages", "smb_message_echoes")


def signature_is_valid(app_secret: str, body: bytes, header: str | None) -> bool:
    """Check X-Hub-Signature-256 ("sha256=<hex HMAC of the raw body>") in constant time.

    Fails closed: with no app secret configured, no delivery is accepted.
    """
    if not app_secret or not header or not header.startswith(SIGNATURE_PREFIX):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    received = header[len(SIGNATURE_PREFIX) :].strip().lower()
    return hmac.compare_digest(expected, received)


def verify_token_matches(configured: str, received: str | None) -> bool:
    """Compare hub.verify_token with the configured token in constant time; False if unset."""
    if not configured or received is None:
        return False
    return hmac.compare_digest(configured.encode(), received.encode())


@dataclass(frozen=True)
class Business:
    """A business (tenant) that a WhatsApp number belongs to."""

    id: str


class BusinessResolver(Protocol):
    """Finds the business for a WhatsApp phone_number_id, or None if it isn't one of ours."""

    async def resolve(self, phone_number_id: str) -> Business | None:
        """Return the business for phone_number_id, or None."""
        ...


@dataclass
class SettingsBusinessResolver:
    """Maps the one configured WHATSAPP_PHONE_NUMBER_ID to WHATSAPP_BUSINESS_ID.

    A stand-in until connecting WhatsApp (WIZ-3) stores each business's phone_number_id in the
    database; that task swaps in a database-backed resolver on app.state.business_resolver.
    """

    numbers: dict[str, Business] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> SettingsBusinessResolver:
        """Map WHATSAPP_PHONE_NUMBER_ID, if set, to WHATSAPP_BUSINESS_ID."""
        numbers = {}
        if settings.whatsapp_phone_number_id:
            numbers[settings.whatsapp_phone_number_id] = Business(id=settings.whatsapp_business_id)
        return cls(numbers=numbers)

    async def resolve(self, phone_number_id: str) -> Business | None:
        """Return the business configured for phone_number_id, or None."""
        return self.numbers.get(phone_number_id)


@dataclass(frozen=True)
class InboundMessage:
    """One customer message from a delivery, with its business, number metadata and contact."""

    business: Business
    metadata: Metadata
    message: Message
    contact: Contact | None


@dataclass(frozen=True)
class StatusUpdate:
    """One status of a message we sent, with its business and number metadata."""

    business: Business
    metadata: Metadata
    status: Status


@dataclass(frozen=True)
class MessageEcho:
    """A message the business typed in the WhatsApp Business app (smb_message_echoes, WIZ-77):
    `message.to` is the customer."""

    business: Business
    metadata: Metadata
    message: Message


class WebhookProcessor(Protocol):
    """Background work for each delivery item. Runs after the 200 has been sent."""

    async def process_message(self, item: InboundMessage) -> None:
        """Handle one inbound message."""
        ...

    async def process_status(self, item: StatusUpdate) -> None:
        """Handle one status update."""
        ...

    async def process_echo(self, item: MessageEcho) -> None:
        """Handle one message sent from the WhatsApp Business app (WIZ-77)."""
        ...


class LoggingProcessor:
    """Logs each item. The app's default processor is app.services.message_store.MessageStore,
    which stores messages and media and applies statuses (WIZ-9, WIZ-10)."""

    async def process_message(self, item: InboundMessage) -> None:
        """Log the message's business, number, ID and type."""
        logger.info(
            "whatsapp message received",
            extra={
                "business_id": item.business.id,
                "phone_number_id": item.metadata.phone_number_id,
                "wa_message_id": item.message.id,
                "message_type": item.message.type,
            },
        )

    async def process_status(self, item: StatusUpdate) -> None:
        """Log the status's business, number, message ID and status."""
        logger.info(
            "whatsapp status received",
            extra={
                "business_id": item.business.id,
                "phone_number_id": item.metadata.phone_number_id,
                "wa_message_id": item.status.id,
                "status": item.status.status,
            },
        )

    async def process_echo(self, item: MessageEcho) -> None:
        """Log the echo's business, number, ID and type."""
        logger.info(
            "whatsapp message echo received",
            extra={
                "business_id": item.business.id,
                "phone_number_id": item.metadata.phone_number_id,
                "wa_message_id": item.message.id,
                "message_type": item.message.type,
            },
        )


@dataclass
class RoutedDelivery:
    """The messages, statuses and echoes of one delivery that belong to a known business."""

    messages: list[InboundMessage] = field(default_factory=list)
    statuses: list[StatusUpdate] = field(default_factory=list)
    echoes: list[MessageEcho] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.messages or self.statuses or self.echoes)


async def route_payload(payload: WebhookPayload, resolver: BusinessResolver) -> RoutedDelivery:
    """Split a delivery into per-business messages, statuses and echoes.

    Changes for an unknown phone_number_id are logged and dropped, as are fields other than
    "messages" and "smb_message_echoes".
    """
    routed = RoutedDelivery()
    if payload.object != "whatsapp_business_account":
        logger.warning("ignoring webhook for unexpected object", extra={"object": payload.object})
        return routed

    for entry in payload.entry:
        for change in entry.changes:
            if change.field not in ROUTED_FIELDS:
                logger.info("ignoring webhook field", extra={"field": change.field})
                continue
            value = change.value
            phone_number_id = value.metadata.phone_number_id
            business = await resolver.resolve(phone_number_id)
            if business is None:
                logger.warning(
                    "ignoring webhook for unknown phone_number_id",
                    extra={"phone_number_id": phone_number_id, "waba_id": entry.id},
                )
                continue

            contacts = {c.wa_id: c for c in value.contacts}
            for message in value.messages:
                routed.messages.append(
                    InboundMessage(
                        business=business,
                        metadata=value.metadata,
                        message=message,
                        contact=contacts.get(message.from_),
                    )
                )
            for status in value.statuses:
                routed.statuses.append(
                    StatusUpdate(business=business, metadata=value.metadata, status=status)
                )
            for echo in value.message_echoes:
                if echo.to:
                    routed.echoes.append(
                        MessageEcho(business=business, metadata=value.metadata, message=echo)
                    )
    return routed


async def run_processor(processor: WebhookProcessor, routed: RoutedDelivery) -> list[str]:
    """Process each item, so one failure doesn't drop the rest of the delivery.

    Returns one line per item that failed (empty when everything was processed), which the
    webhook call log stores.
    """
    errors: list[str] = []
    for message in routed.messages:
        try:
            await processor.process_message(message)
        except Exception as exc:
            logger.exception(
                "failed to process whatsapp message", extra={"wa_message_id": message.message.id}
            )
            errors.append(f"message {message.message.id}: {type(exc).__name__}: {exc}")
    for status in routed.statuses:
        try:
            await processor.process_status(status)
        except Exception as exc:
            logger.exception(
                "failed to process whatsapp status", extra={"wa_message_id": status.status.id}
            )
            errors.append(f"status {status.status.id}: {type(exc).__name__}: {exc}")
    for echo in routed.echoes:
        try:
            await processor.process_echo(echo)
        except Exception as exc:
            logger.exception(
                "failed to process whatsapp message echo",
                extra={"wa_message_id": echo.message.id},
            )
            errors.append(f"echo {echo.message.id}: {type(exc).__name__}: {exc}")
    return errors
