"""Pausing a chat's auto-replies so a team member can take over (WIZ-77).

Purpose:
    A chat is paused, with a reason and a time, in three ways:

    - handoff:<reason>: the admin's handoff check found that the customer asked for a person,
      was rude or agitated, or was unhappy with the bot's answer (asked_for_human, rude,
      agitated, unhappy_with_reply). The ReplyWorker sends AUTO_REPLY_HANDOFF_TEXT and pauses
      the chat (app.services.auto_reply).
    - team_replied: a team member wrote to the customer from the WhatsApp Business app. Meta
      reports it as an smb_message_echoes webhook (numbers on both the app and the Cloud API,
      "coexistence"), or, as a fallback, as a status for a wamid WizBot never sent.
    - admin: the Pause button on the Chats page.

    The pause never ends by itself: only Resume on the Chats page (or RESET CHAT, which deletes
    the chat) turns replies back on, and Resume clears the reason. Pausing a chat also skips
    its queued reply jobs (skip_reason paused); a job that is already being written is stopped
    by the worker's switch check just before sending. A chat that is already paused keeps its
    first reason and time.

    WizBot's own sends never count as team replies: stored sends are saved before the Graph
    API call (WIZ-28), so their wamids are known, and sends that are not stored (the RESET CHAT
    confirmation, WIZ-50) are remembered here for a while (OwnSends).

How it is used:
    app.services.auto_reply (handoff and the admin's pause), app.services.message_store (echoes
    and unknown statuses) and app.services.whatsapp_send (remember_own_send). Tested in
    tests/test_handoff.py.

Contents:
    HANDOFF_REASONS, TEAM_REPLIED, ADMIN, handoff_reason(reason): the pause reasons.
    pause_conversation(session, conversation, reason, at): pause one chat in the caller's
        transaction and skip its queued jobs.
    pause_for_team_reply(session, business_id, wa_id, at, reason): find the customer's chat
        and pause it.
    OwnSends, OWN_SENDS, remember_own_send(wamid), is_own_send(wamid): wamids of our sends
        that have no messages row.
"""

from __future__ import annotations

import logging
import uuid
from collections import OrderedDict
from datetime import datetime
from threading import Lock

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auto_reply import ReplyJob, ReplyJobStatus, SkipReason
from app.models.messaging import Contact, Conversation
from app.schemas.conversations import utc

logger = logging.getLogger(__name__)

# What the admin's handoff check can return (wizbot_admin.handoff.REASONS).
HANDOFF_REASONS = ("asked_for_human", "rude", "agitated", "unhappy_with_reply")
HANDOFF_PREFIX = "handoff:"
TEAM_REPLIED = "team_replied"
ADMIN = "admin"


def handoff_reason(reason: str | None) -> str:
    """The stored pause reason for a handoff: "handoff:<reason>", unknown reasons kept as
    "handoff:other" so a new admin reason never breaks a reply."""
    reason = (reason or "").strip().lower()
    return HANDOFF_PREFIX + (reason if reason in HANDOFF_REASONS else "other")


async def pause_conversation(
    session: AsyncSession, conversation: Conversation, reason: str, at: datetime
) -> bool:
    """Pause the chat in the caller's transaction and skip its queued reply jobs. Returns True
    if it was not paused before (an already paused chat keeps its first reason and time)."""
    newly = not conversation.auto_reply_paused
    if newly:
        conversation.auto_reply_paused = True
        conversation.auto_reply_paused_reason = reason
        conversation.auto_reply_paused_at = at
    elif not conversation.auto_reply_paused_reason:
        conversation.auto_reply_paused_reason = reason
        conversation.auto_reply_paused_at = conversation.auto_reply_paused_at or at
    await session.execute(
        update(ReplyJob)
        .where(
            ReplyJob.business_id == conversation.business_id,
            ReplyJob.conversation_id == conversation.id,
            ReplyJob.status == ReplyJobStatus.QUEUED,
        )
        .values(
            status=ReplyJobStatus.SKIPPED,
            skip_reason=SkipReason.PAUSED,
            lease_expires_at=None,
            finished_at=at,
        )
    )
    return newly


async def pause_for_team_reply(
    session: AsyncSession,
    business_id: str,
    wa_id: str,
    at: datetime,
    *,
    source: str,
) -> uuid.UUID | None:
    """Pause the chat with customer `wa_id` because a team member wrote to them at `at`.

    Returns the conversation id, or None when the business has no chat with that number, or
    the message is older than the customer's first message (a chat started again after RESET
    CHAT must not be paused by a reply to the old one). Commits nothing: the caller's
    transaction does. `source` (echo or unknown_status) only goes to the log.
    """
    row = (
        await session.execute(
            select(Conversation, Contact)
            .join(
                Contact,
                (Contact.business_id == Conversation.business_id)
                & (Contact.id == Conversation.contact_id),
            )
            .where(Contact.business_id == business_id, Contact.wa_id == wa_id)
        )
    ).first()
    if row is None:
        logger.info(
            "team reply for a customer with no chat",
            extra={"business_id": business_id, "source": source},
        )
        return None
    conversation, contact = row
    if utc(at) < utc(contact.first_seen_at):
        logger.info(
            "team reply older than the chat; not paused",
            extra={"business_id": business_id, "conversation_id": str(conversation.id)},
        )
        return None
    newly = await pause_conversation(session, conversation, TEAM_REPLIED, at)
    logger.info(
        "auto-replies paused: team replied" if newly else "team replied in a paused chat",
        extra={
            "business_id": business_id,
            "conversation_id": str(conversation.id),
            "source": source,
        },
    )
    return conversation.id


class OwnSends:
    """The last `size` wamids of messages WizBot sent without storing them (thread-safe)."""

    def __init__(self, size: int = 1000) -> None:
        self.size = size
        self._wamids: OrderedDict[str, None] = OrderedDict()
        self._lock = Lock()

    def remember(self, wamid: str) -> None:
        """Remember one wamid, forgetting the oldest past `size`."""
        with self._lock:
            self._wamids[wamid] = None
            self._wamids.move_to_end(wamid)
            while len(self._wamids) > self.size:
                self._wamids.popitem(last=False)

    def __contains__(self, wamid: object) -> bool:
        with self._lock:
            return wamid in self._wamids

    def clear(self) -> None:
        """Forget everything (tests)."""
        with self._lock:
            self._wamids.clear()


OWN_SENDS = OwnSends()


def remember_own_send(wamid: str) -> None:
    """Note a wamid WizBot sent without a messages row, so its statuses never pause a chat."""
    OWN_SENDS.remember(wamid)


def is_own_send(wamid: str) -> bool:
    """Whether WizBot sent this wamid without storing it (see remember_own_send)."""
    return wamid in OWN_SENDS
