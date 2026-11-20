"""WhatsApp webhook logic: signature and verify-token checks, business lookup, and routing.

The HTTP layer (app.api.whatsapp) stays thin. It calls into here so storage (WIZ-9), status and
media handling (WIZ-10) and the real business lookup (WIZ-3) can replace the defaults below
without touching the endpoint.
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
    if not configured or received is None:
        return False
    return hmac.compare_digest(configured.encode(), received.encode())


@dataclass(frozen=True)
class Business:
    id: str


class BusinessResolver(Protocol):
    async def resolve(self, phone_number_id: str) -> Business | None: ...


@dataclass
class SettingsBusinessResolver:
    """Maps the one configured WHATSAPP_PHONE_NUMBER_ID to WHATSAPP_BUSINESS_ID.

    A stand-in until connecting WhatsApp (WIZ-3) stores each business's phone_number_id in the
    database; that task swaps in a database-backed resolver on app.state.business_resolver.
    """

    numbers: dict[str, Business] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> SettingsBusinessResolver:
        numbers = {}
        if settings.whatsapp_phone_number_id:
            numbers[settings.whatsapp_phone_number_id] = Business(id=settings.whatsapp_business_id)
        return cls(numbers=numbers)

    async def resolve(self, phone_number_id: str) -> Business | None:
        return self.numbers.get(phone_number_id)


@dataclass(frozen=True)
class InboundMessage:
    business: Business
    metadata: Metadata
    message: Message
    contact: Contact | None


@dataclass(frozen=True)
class StatusUpdate:
    business: Business
    metadata: Metadata
    status: Status


class WebhookProcessor(Protocol):
    """Background work for each delivery item. Runs after the 200 has been sent."""

    async def process_message(self, item: InboundMessage) -> None: ...

    async def process_status(self, item: StatusUpdate) -> None: ...


class LoggingProcessor:
    """Logs each item. The app's default processor is app.services.message_store.MessageStore,
    which stores messages (WIZ-9) and, until statuses are stored (WIZ-10), logs them with this."""

    async def process_message(self, item: InboundMessage) -> None:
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
        logger.info(
            "whatsapp status received",
            extra={
                "business_id": item.business.id,
                "phone_number_id": item.metadata.phone_number_id,
                "wa_message_id": item.status.id,
                "status": item.status.status,
            },
        )


@dataclass
class RoutedDelivery:
    messages: list[InboundMessage] = field(default_factory=list)
    statuses: list[StatusUpdate] = field(default_factory=list)


async def route_payload(payload: WebhookPayload, resolver: BusinessResolver) -> RoutedDelivery:
    """Split a delivery into per-business messages and statuses.

    Changes for an unknown phone_number_id are logged and dropped, as are non-"messages" fields.
    """
    routed = RoutedDelivery()
    if payload.object != "whatsapp_business_account":
        logger.warning("ignoring webhook for unexpected object", extra={"object": payload.object})
        return routed

    for entry in payload.entry:
        for change in entry.changes:
            if change.field != "messages":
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
    return routed


async def run_processor(processor: WebhookProcessor, routed: RoutedDelivery) -> None:
    """Process each item, so one failure doesn't drop the rest of the delivery."""
    for message in routed.messages:
        try:
            await processor.process_message(message)
        except Exception:
            logger.exception(
                "failed to process whatsapp message", extra={"wa_message_id": message.message.id}
            )
    for status in routed.statuses:
        try:
            await processor.process_status(status)
        except Exception:
            logger.exception(
                "failed to process whatsapp status", extra={"wa_message_id": status.status.id}
            )
