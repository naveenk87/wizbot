"""SQLAlchemy models. Import every model module here so Alembic autogenerate sees it.

Re-exports Base and the messaging models, so callers can write `from app.models import Message`.
"""

from app.models.auto_reply import (
    AutoReplySetting,
    ReplyJob,
    ReplyJobStatus,
    ReplyKind,
    SkipReason,
)
from app.models.availability import AvailabilityCheck, AvailabilityFeed
from app.models.base import Base
from app.models.customer_stage import (
    STAGE_LABELS,
    CustomerStage,
    CustomerStageEvent,
    CustomerStageKey,
    StageSource,
)
from app.models.customer_summary import CustomerSummary
from app.models.guest_details import GuestDetails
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
from app.models.webhook_log import (
    ProcessingResult,
    SignatureResult,
    WebhookEvent,
    WebhookEventType,
)

__all__ = [
    "MEDIA_MESSAGE_TYPES",
    "STAGE_LABELS",
    "AutoReplySetting",
    "AvailabilityCheck",
    "AvailabilityFeed",
    "Base",
    "Contact",
    "Conversation",
    "CustomerStage",
    "CustomerStageEvent",
    "CustomerStageKey",
    "CustomerSummary",
    "DeliveryStatus",
    "GuestDetails",
    "Media",
    "MediaStatus",
    "Message",
    "MessageDirection",
    "MessageStatus",
    "MessageStatusEvent",
    "ProcessingResult",
    "ReplyJob",
    "ReplyJobStatus",
    "ReplyKind",
    "SignatureResult",
    "SkipReason",
    "StageSource",
    "StoredMessageType",
    "WebhookEvent",
    "WebhookEventType",
]
