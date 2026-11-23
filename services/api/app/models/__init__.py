"""SQLAlchemy models. Import every model module here so Alembic autogenerate sees it.

Re-exports Base and the messaging models, so callers can write `from app.models import Message`.
"""

from app.models.base import Base
from app.models.messaging import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from app.models.webhook_log import (
    ProcessingResult,
    SignatureResult,
    WebhookEvent,
    WebhookEventType,
)

__all__ = [
    "Base",
    "Contact",
    "Conversation",
    "Message",
    "MessageDirection",
    "MessageStatus",
    "ProcessingResult",
    "SignatureResult",
    "StoredMessageType",
    "WebhookEvent",
    "WebhookEventType",
]
