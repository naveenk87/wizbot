"""SQLAlchemy models. Import every model module here so Alembic autogenerate sees it."""

from app.models.base import Base
from app.models.messaging import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)

__all__ = [
    "Base",
    "Contact",
    "Conversation",
    "Message",
    "MessageDirection",
    "MessageStatus",
    "StoredMessageType",
]
