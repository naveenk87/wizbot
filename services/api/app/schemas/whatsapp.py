"""Payloads Meta's WhatsApp Cloud API sends to the webhook.

Shape: payload > entry[] > changes[] > value, where value carries metadata.phone_number_id plus
any of contacts[], messages[] and statuses[]. Only the fields we route on are required. Everything
else is optional and unknown fields are kept (extra="allow"), so new message types or fields Meta
adds don't make a delivery fail validation. See
https://developers.facebook.com/docs/whatsapp/cloud-api/webhooks/components
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Metadata(_Model):
    display_phone_number: str | None = None
    phone_number_id: str


class Profile(_Model):
    name: str | None = None


class Contact(_Model):
    wa_id: str
    profile: Profile | None = None


class TextBody(_Model):
    body: str


class MessageContext(_Model):
    """Present when the customer replies to, or forwards, an earlier message."""

    from_: str | None = Field(default=None, alias="from")
    id: str | None = None


class Message(_Model):
    id: str
    from_: str = Field(alias="from")
    timestamp: str
    type: str
    text: TextBody | None = None
    context: MessageContext | None = None
    # Media and interactive types (image, audio, document, location, button, interactive, ...)
    # arrive as extra fields named after `type`; WIZ-10 handles media.

    def body_for_type(self) -> dict[str, Any] | None:
        """The type-specific object, e.g. the "image" dict for an image message."""
        value = getattr(self, self.type, None)
        if isinstance(value, BaseModel):
            return value.model_dump(by_alias=True)
        return value if isinstance(value, dict) else None


class StatusError(_Model):
    code: int | None = None
    title: str | None = None
    message: str | None = None


class Status(_Model):
    id: str
    status: str  # sent, delivered, read, failed
    timestamp: str
    recipient_id: str
    errors: list[StatusError] = Field(default_factory=list)


class ChangeValue(_Model):
    messaging_product: str | None = None
    metadata: Metadata
    contacts: list[Contact] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    statuses: list[Status] = Field(default_factory=list)


class Change(_Model):
    field: str
    value: ChangeValue


class Entry(_Model):
    id: str  # WhatsApp Business Account ID
    changes: list[Change] = Field(default_factory=list)


class WebhookPayload(_Model):
    object: str
    entry: list[Entry] = Field(default_factory=list)
