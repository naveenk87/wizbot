"""Request model for the WhatsApp Cloud API webhook (POST /webhooks/whatsapp).

Purpose:
    Shape: payload > entry[] > changes[] > value, where value carries metadata.phone_number_id
    plus any of contacts[], messages[] and statuses[] (field "messages"), or message_echoes[]
    (field "smb_message_echoes", WIZ-77: messages the business typed in the WhatsApp Business
    app, on a number that is on both the app and the Cloud API). Only the fields we route on
    are required.
    Newer or undocumented fields Meta sends (user_id, country_code, from_user_id,
    from_logical_id) are optional, and anything we don't model (such as internal_1p_only_data)
    is ignored rather than rejected, so a change on Meta's side doesn't make deliveries fail
    validation. See https://developers.facebook.com/docs/whatsapp/cloud-api/webhooks/components

How it is used:
    app.api.whatsapp validates the raw body with WebhookPayload.model_validate() after the
    signature check, and publishes these models in the OpenAPI schema.
    app.services.whatsapp_webhook routes the result; app.services.message_store stores
    Message.raw. Tested in tests/test_whatsapp_webhook_model.py.

Contents:
    WebhookPayload > Entry > Change > ChangeValue: the delivery envelope.
    Metadata, Contact, Profile: the business number and the customer.
    Message (with TextContent, MediaContent, MessageContext): one customer message; `raw`
    keeps its JSON exactly as sent and `kind` maps `type` onto MessageType.
    Status, StatusError: the delivery status of a message we sent.
    MessageType: the message types we know, with UNKNOWN as the fallback.
    UnixTimestamp: a datetime field type that accepts Meta's Unix-seconds strings.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    model_validator,
)


def _parse_unix_seconds(value: Any) -> Any:
    """Meta sends timestamps as strings of Unix seconds, e.g. "1795191888"."""
    if isinstance(value, str) and value.strip().isdigit():
        return datetime.fromtimestamp(int(value), UTC)
    if isinstance(value, int) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, UTC)
    return value


UnixTimestamp = Annotated[datetime, BeforeValidator(_parse_unix_seconds)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class MessageType(StrEnum):
    """Message types we know about. Anything else maps to UNKNOWN via Message.kind."""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"
    STICKER = "sticker"
    LOCATION = "location"
    CONTACTS = "contacts"
    INTERACTIVE = "interactive"
    BUTTON = "button"
    REACTION = "reaction"
    ORDER = "order"
    SYSTEM = "system"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class Metadata(_Model):
    """The business phone number the delivery is for."""

    display_phone_number: str | None = None
    phone_number_id: str = Field(description="Meta's ID for the business phone number.")


class Profile(_Model):
    """The customer's WhatsApp profile."""

    name: str | None = None


class Contact(_Model):
    """The customer who sent the message(s) in this change."""

    wa_id: str = Field(description="The customer's WhatsApp number.")
    profile: Profile | None = None
    user_id: str | None = Field(default=None, description="Newer field, e.g. 'GB.1000…'.")
    country_code: str | None = Field(default=None, description="Newer field, e.g. 'GB'.")


class TextContent(_Model):
    """Body of a text message."""

    body: str


class MediaContent(_Model):
    """Image, audio, video, document or sticker. app.services.media downloads the file."""

    id: str | None = None
    mime_type: str | None = None
    sha256: str | None = None
    caption: str | None = None
    filename: str | None = None


class MessageContext(_Model):
    """Present when the customer replies to, or forwards, an earlier message."""

    from_: str | None = Field(default=None, alias="from")
    id: str | None = None


class Message(_Model):
    """One message from a customer."""

    id: str = Field(description="WhatsApp message ID (wamid…).")
    from_: str = Field(alias="from", description="The sender's WhatsApp number.")
    to: str | None = Field(
        default=None,
        description="smb_message_echoes only (WIZ-77): the customer the business wrote to.",
    )
    timestamp: UnixTimestamp = Field(description="When it was sent, parsed to a UTC datetime.")
    type: str = Field(
        description="Message type as Meta sent it. Use `kind` for the enum with a fallback."
    )
    from_user_id: str | None = None
    from_logical_id: str | None = None
    text: TextContent | None = None
    context: MessageContext | None = None
    image: MediaContent | None = None
    audio: MediaContent | None = None
    video: MediaContent | None = None
    document: MediaContent | None = None
    sticker: MediaContent | None = None
    # Less common types are kept as plain dicts until a ticket needs them typed.
    location: dict[str, Any] | None = None
    interactive: dict[str, Any] | None = None
    button: dict[str, Any] | None = None
    reaction: dict[str, Any] | None = None

    _raw: dict[str, Any] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _keep_raw(cls, data: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        """Keep the message object exactly as received, including fields we don't model."""
        message = handler(data)
        if isinstance(data, dict):
            message._raw = copy.deepcopy(data)
        return message

    @property
    def raw(self) -> dict[str, Any]:
        """The message JSON as Meta sent it (or as dumped, for a model built in code)."""
        return self._raw or self.model_dump(mode="json", by_alias=True, exclude_none=True)

    @property
    def kind(self) -> MessageType:
        """`type` as an enum, or MessageType.UNKNOWN for a type we don't know yet."""
        try:
            return MessageType(self.type)
        except ValueError:
            return MessageType.UNKNOWN

    @property
    def timestamp_unix(self) -> int:
        """The raw Unix seconds Meta sent."""
        return int(self.timestamp.timestamp())

    def body_for_type(self) -> dict[str, Any] | None:
        """The type-specific object, e.g. the "image" content for an image message."""
        value = getattr(self, self.type, None) if self.type.isidentifier() else None
        if isinstance(value, BaseModel):
            return value.model_dump(by_alias=True, exclude_none=True)
        return value if isinstance(value, dict) else None


class StatusError(_Model):
    """Why a sent message failed."""

    code: int | None = None
    title: str | None = None
    message: str | None = None


class Status(_Model):
    """Delivery status of a message we sent. app.services.message_store applies it."""

    id: str
    status: str = Field(description="sent, delivered, read or failed.")
    timestamp: UnixTimestamp
    recipient_id: str
    errors: list[StatusError] = Field(default_factory=list)


class ChangeValue(_Model):
    """What changed: messages from customers and/or statuses of messages we sent."""

    messaging_product: str | None = None
    metadata: Metadata
    contacts: list[Contact] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    statuses: list[Status] = Field(default_factory=list)
    message_echoes: list[Message] = Field(
        default_factory=list,
        description=(
            "smb_message_echoes (WIZ-77): messages sent from the WhatsApp Business app; "
            "`from` is the business number and `to` the customer."
        ),
    )


class Change(_Model):
    """One change notification. We act on field "messages" and "smb_message_echoes"."""

    field: str
    value: ChangeValue


class Entry(_Model):
    """Changes for one WhatsApp Business Account."""

    id: str = Field(description="WhatsApp Business Account ID.")
    changes: list[Change] = Field(default_factory=list)


class WebhookPayload(_Model):
    """The body Meta POSTs to /webhooks/whatsapp."""

    object: str = Field(description='Always "whatsapp_business_account" for WhatsApp.')
    entry: list[Entry]
