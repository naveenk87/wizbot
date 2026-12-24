"""Auto-replies to inbound WhatsApp messages: the queue, the worker and the switches (WIZ-40).

Purpose:
    The webhook stays fast: MessageStore writes a reply_jobs row (queue_reply_job) in the same
    transaction as each new inbound message, so a repeated delivery never makes a second job.
    ReplyWorker, a loop in the lifespan, then claims due jobs with SELECT ... FOR UPDATE SKIP
    LOCKED (so two API tasks never answer the same message), and for each one:

    1. Skips it, recording why, when auto-replies are off for the business (or globally),
       paused for the conversation, the message has no text (image, audio, ...; WIZ-59: except
       a likely deposit screenshot after a discount offer, which gets
       AUTO_REPLY_DEPOSIT_ACK_TEXT without an admin call, see _expects_deposit), it is older
       than AUTO_REPLY_MAX_AGE_SECONDS, a newer text message in the same chat has a job (that
       job answers the whole burst), or the chat had AUTO_REPLY_MAX_PER_CONVERSATION_PER_HOUR
       replies in the last hour.
    2. Builds the context here, where the data lives: the burst (every customer message since
       the last one that was handled on its own, joined in order as the question), the stage
       (WIZ-39), the summary (WIZ-38), recent_history before the burst (WIZ-36), first_reply
       (WIZ-42: no outbound message in the conversation yet, so the admin can open with the
       business's welcome line) and, when the business has a MeruSync property, the
       availability snapshot (WIZ-47, WIZ-49, app.services.availability). Every read uses
       the job's business_id.
    3. Asks the admin for the reply (app.services.admin_client, POST /internal/replies), which
       runs answer_question(model_task="chat_reply") and logs it to knowledge_questions.
    4. answered / greeted (WIZ-42: the welcome line alone, for a first message such as "Hi"):
       sends the reply. no_answer / nothing_relevant / availability_unconfirmed: sends
       AUTO_REPLY_FALLBACK_TEXT (after the admin's welcome sentence on a first reply, WIZ-52),
       at most once per chat per AUTO_REPLY_FALLBACK_COOLDOWN_MINUTES (else skipped,
       fallback_cooldown). timeout / unavailable / admin down: retried with backoff up to
       AUTO_REPLY_MAX_ATTEMPTS, then the fallback (same cooldown) and the job is failed.
       handoff (WIZ-77: the admin's handoff check found the customer asked for a person, or
       was rude, agitated or unhappy with the last answer): sends AUTO_REPLY_HANDOFF_TEXT
       (after the welcome on a first reply) and pauses the chat, with reason
       handoff:<reason>, in the transaction that commits the send (app.services.handoff). It
       has no cooldown; later messages are skipped (paused) until Resume on the Chats page.
    5. Sends through a ReplySender: by default WIZ-12's SendService
       (app.services.whatsapp_send), which saves the outbound message first (WIZ-28), checks
       the 24-hour window and calls the Graph API. UnavailableSender, which refuses, is kept
       for tests.
    6. After a sent reply, asks the admin to refresh the customer summary when due. A failed
       refresh never touches the job. An availability check the admin made (WIZ-47) is kept
       as the contact's last check; availability_unconfirmed sends the fallback. The guest
       details the admin read for the reply (WIZ-75: name, dates, party, chosen rooms,
       special requests) are stored against the chat straight away
       (GuestDetailsStore.record), before sending, so every later reply has them.

    Never the same message twice in a row (WIZ-80): the admin gets our last message as
    `last_reply` and rewords an answer that repeats it. Whatever is about to go out, fallback
    and handoff text included, is compared with it once more here and not sent when it is the
    same (skipped, repeated); a handoff still pauses the chat.

    The switches are checked again just before sending, so turning auto-replies off or pausing
    a chat stops a reply that is still being written. Nothing here logs message or reply text:
    logs carry ids, statuses and timings only.

How it is used:
    app.main builds AutoReplyConfig.from_settings(settings), passes it to MessageStore, and
    when AUTO_REPLY_ENABLED runs reply_loop(ReplyWorker(...)). app.api.auto_replies uses
    AutoReplyStore for the switches. Tested in tests/test_auto_reply.py (SQLite) and
    tests/api/test_auto_reply.py (Postgres: SKIP LOCKED, the unique message_id).

Contents:
    AutoReplyConfig: the AUTO_REPLY_* settings and the context flags.
    ANSWERABLE_TYPES, is_answerable(message): which stored messages have text to answer.
    same_reply(text, last_reply), last_sent_text(session, ...): the no-repeat check (WIZ-80).
    queue_reply_job(session, ...): add the job for a new inbound message.
    AutoReplyStore: the business switch and the per-conversation pause.
    OutgoingReply, ReplySender, SendNotAvailable, UnavailableSender: the WIZ-12 seam.
    ReplyWorker: claim(), process(job_id), run_once().
    reply_loop(worker, interval_seconds): run the worker until cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.auto_reply import (
    AutoReplySetting,
    ReplyJob,
    ReplyJobStatus,
    ReplyKind,
    SkipReason,
)
from app.models.customer_stage import DEFAULT_STAGE, CustomerStage, CustomerStageKey
from app.models.messaging import (
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from app.schemas.conversations import utc
from app.schemas.guest_details import GuestDetailsRead
from app.services.admin_client import AdminAnswer, AdminUnavailable, AnswerSource
from app.services.availability import AvailabilityService
from app.services.chat_history import SKIPPED_TYPES, history_cutoff, recent_history
from app.services.customer_stages import ContactNotFound
from app.services.customer_summaries import SummaryStore
from app.services.guest_details import GuestDetailsStore, as_json
from app.services.handoff import ADMIN, handoff_reason, pause_conversation

logger = logging.getLogger(__name__)

# Text messages, and interactive/button replies (stored as interactive, with the title).
ANSWERABLE_TYPES = (StoredMessageType.TEXT, StoredMessageType.INTERACTIVE)
# Most customer messages joined into one question, and its size cap (the admin caps too).
MAX_BURST_MESSAGES = 10
MAX_QUESTION_CHARS = 4000
# Answer statuses whose reply_text is sent (greeted: the welcome line alone, WIZ-42), and those
# that send the fallback straight away; anything else is retried first.
REPLY_STATUSES = ("answered", "greeted", "deposit_ack")
# WIZ-59 (Naveen): after a discount offer the guest pays a deposit by transfer and sends a
# screenshot. An image or document then gets AUTO_REPLY_DEPOSIT_ACK_TEXT (no admin call), once
# per discount ask, when the chat had a customer discount ask in the last DEPOSIT_WINDOW that
# we answered before the screenshot. The pattern matches the admin's
# wizbot_admin.answering.asks_for_discount (WIZ-56): keep the two in step.
DEPOSIT_ACK_STATUS = "deposit_ack"
DEPOSIT_PROOF_TYPES = (StoredMessageType.IMAGE, StoredMessageType.DOCUMENT)
DEPOSIT_WINDOW = timedelta(days=7)
# WIZ-70: text of our replies that ask for the deposit screenshot (admin availability.py
# DEPOSIT_STEP), lower case.
DEPOSIT_REQUEST_PHRASE = "send us a screenshot"
_DISCOUNT = re.compile(
    r"\b(?:discount\w*|cheaper|concessions?|negotiat\w*|bargain\w*|"
    r"(?:any|special|best)\s+(?:offers?|deals?)|"
    r"(?:best|better|final|last|lowest|lower|reduced?|less|lesser)\s+(?:the\s+)?"
    r"(?:price|rate|tariff)s?|"
    r"(?:reduce|lower|bring\s+down)\s+(?:the\s+|your\s+)?(?:price|rate|tariff|cost)s?)\b",
    re.I,
)
# availability_unconfirmed (WIZ-47): the guest asked about dates while the MeruSync data was
# missing or stale, so the fallback ("we'll get back to you shortly") goes out.
FALLBACK_STATUSES = ("no_answer", "nothing_relevant", "availability_unconfirmed")
# WIZ-77: the customer needs a person; the handoff text goes out and the chat is paused.
HANDOFF_STATUS = "handoff"
RETRY_BACKOFF_SECONDS = 2.0


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AutoReplyConfig:
    """How auto-replies behave; see the AUTO_REPLY_* settings in app.config."""

    enabled: bool = False
    debounce_seconds: float = 5.0
    max_age_seconds: int = 600
    max_attempts: int = 3
    max_per_conversation_per_hour: int = 20
    fallback_text: str = (
        "Thanks for your message. I'll check with the team and get back to you shortly."
    )
    fallback_cooldown_minutes: int = 60
    deposit_ack_text: str = (
        "Thank you for sending the transfer. The team will block the room and confirm shortly."
    )
    # WIZ-77: the reply when the admin's handoff check says the customer needs a person
    # (the check itself is switched by the admin's AUTO_REPLY_HANDOFF_ENABLED).
    handoff_text: str = "One of our team members will get back to you shortly."
    poll_interval_seconds: float = 1.0
    lease_seconds: int = 120
    retry_backoff_seconds: float = RETRY_BACKOFF_SECONDS
    stages_enabled: bool = True
    summary_enabled: bool = True
    history_messages: int = 10
    history_max_age_hours: float = 24.0

    @classmethod
    def from_settings(cls, settings: Settings) -> AutoReplyConfig:
        """The config from the API's Settings."""
        return cls(
            enabled=settings.auto_reply_enabled,
            debounce_seconds=settings.auto_reply_debounce_seconds,
            max_age_seconds=settings.auto_reply_max_age_seconds,
            max_attempts=max(1, settings.auto_reply_max_attempts),
            max_per_conversation_per_hour=settings.auto_reply_max_per_conversation_per_hour,
            fallback_text=settings.auto_reply_fallback_text,
            fallback_cooldown_minutes=settings.auto_reply_fallback_cooldown_minutes,
            deposit_ack_text=settings.auto_reply_deposit_ack_text,
            handoff_text=settings.auto_reply_handoff_text,
            poll_interval_seconds=settings.auto_reply_poll_interval_seconds,
            lease_seconds=settings.auto_reply_lease_seconds,
            stages_enabled=settings.customer_stages_enabled,
            summary_enabled=settings.customer_summary_enabled,
            history_messages=settings.chat_history_messages,
            history_max_age_hours=settings.chat_history_max_age_hours,
        )


def is_answerable(message: Message) -> bool:
    """Whether the message has text to answer: a text message or an interactive reply."""
    return message.type in ANSWERABLE_TYPES and bool((message.text_body or "").strip())


# WIZ-80 (Naveen): never the same answer twice in a row. The same rule as the admin's
# wizbot_admin.answering.same_reply: keep the two in step.
_OPENERS = ("okay", "ok", "thanks", "thank", "you", "sure")
_MIN_REPEAT_WORDS = 4
MAX_LAST_REPLY_CHARS = 4096  # the admin's cap for last_reply


def _reply_words(text: str) -> list[str]:
    words = re.findall(r"\w+", text.lower())
    while words and words[0] in _OPENERS:
        words.pop(0)
    return words


def same_reply(text: str, last_reply: str) -> bool:
    """Whether `text` only repeats `last_reply`: the same words whatever the case, punctuation
    or opening "Okay" / "Thanks", or the end of it (it had the welcome line in front)."""
    new, last = _reply_words(text), _reply_words(last_reply)
    if not new or not last:
        return bool(text.strip()) and text.strip() == last_reply.strip()
    if new in (last, _reply_words(last_reply.partition("\n\n")[2])):  # without the welcome
        return True
    return len(new) >= _MIN_REPEAT_WORDS and last[-len(new) :] == new


async def last_sent_text(
    session: AsyncSession, business_id: str, conversation_id: uuid.UUID
) -> str:
    """The text of the last message we sent in the chat, by the bot or the team, however old;
    "" when there is none (or it had no text). Failed sends don't count (the customer never
    saw them), nor does anything before the AI history was cleared (WIZ-43)."""
    cutoff = await history_cutoff(session, business_id, conversation_id)
    text = await session.scalar(
        select(Message.text_body)
        .where(
            Message.business_id == business_id,
            Message.conversation_id == conversation_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.type.not_in(SKIPPED_TYPES),
            Message.status != MessageStatus.FAILED,
            *([Message.sent_at > cutoff] if cutoff is not None else []),
        )
        .order_by(Message.sent_at.desc(), Message.created_at.desc())
        .limit(1)
    )
    return text or ""


def queue_reply_job(
    session: AsyncSession,
    *,
    business_id: str,
    conversation_id: uuid.UUID,
    contact_id: uuid.UUID,
    message_id: uuid.UUID,
    config: AutoReplyConfig,
    now: datetime | None = None,
) -> ReplyJob:
    """Add the reply job for a new inbound message to the caller's transaction.

    It is due after the debounce. Every inbound message gets one, whatever its type; the
    worker decides whether to answer, so a skipped job still says why.
    """
    job = ReplyJob(
        id=uuid.uuid4(),
        business_id=business_id,
        conversation_id=conversation_id,
        contact_id=contact_id,
        message_id=message_id,
        status=ReplyJobStatus.QUEUED,
        attempts=0,
        not_before=(now or _now()) + timedelta(seconds=config.debounce_seconds),
    )
    session.add(job)
    return job


class ConversationNotFound(LookupError):
    """The business has no conversation with this id."""


class AutoReplyStore:
    """One business's auto-reply switch and per-conversation pauses."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    async def get(self) -> AutoReplySetting | None:
        """The business's setting row, or None (which means off)."""
        return await self.session.get(AutoReplySetting, self.business_id)

    async def set(self, enabled: bool, *, updated_by: str | None = None) -> AutoReplySetting:
        """Turn auto-replies on or off for the business, and commit."""
        row = await self.get()
        if row is None:
            row = AutoReplySetting(business_id=self.business_id)
            self.session.add(row)
        row.enabled = enabled
        row.updated_by = updated_by
        row.updated_at = _now()
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def set_paused(self, conversation_id: uuid.UUID, paused: bool) -> bool:
        """Pause (reason admin) or resume auto-replies for one conversation, and commit.
        Resuming clears the reason and time (WIZ-77). Raises ConversationNotFound for another
        business's (or no) conversation."""
        conversation = (
            await self.session.execute(
                select(Conversation).where(
                    Conversation.business_id == self.business_id,
                    Conversation.id == conversation_id,
                )
            )
        ).scalar_one_or_none()
        if conversation is None:
            raise ConversationNotFound(str(conversation_id))
        if paused:
            await pause_conversation(self.session, conversation, ADMIN, _now())
        else:
            conversation.auto_reply_paused = False
            conversation.auto_reply_paused_reason = None
            conversation.auto_reply_paused_at = None
        await self.session.commit()
        return paused


# ----- The send seam (WIZ-12) -----


@dataclass(frozen=True)
class OutgoingReply:
    """One reply to send: the text goes only to the sender, never to a log."""

    business_id: str
    conversation_id: uuid.UUID
    contact_id: uuid.UUID
    reply_to_message_id: uuid.UUID
    text: str
    kind: ReplyKind


class ReplySender(Protocol):
    """WIZ-12's send function: saves the outbound message first (WIZ-28), checks the 24-hour
    window, calls the Graph API with retries, and returns the stored message id. Raises on a
    failed send (the outbound row then shows failed in Chats)."""

    async def send_reply(self, reply: OutgoingReply) -> uuid.UUID:
        """Send the reply and return the outbound message id."""
        ...


class SendNotAvailable(RuntimeError):
    """No send service is wired in yet."""


class UnavailableSender:
    """A sender that refuses, so jobs fail visibly (tests; the app uses WIZ-12's SendService)."""

    async def send_reply(self, reply: OutgoingReply) -> uuid.UUID:
        """Refuse: sending replies needs the WIZ-12 send service."""
        raise SendNotAvailable("sending replies needs the WIZ-12 send service")


# ----- The worker -----


@dataclass
class _Work:
    """What process() loaded for one job before calling the admin."""

    job_id: uuid.UUID
    attempts: int
    business_id: str
    conversation_id: uuid.UUID
    contact_id: uuid.UUID
    message_id: uuid.UUID
    burst: list[Message]
    body: dict[str, Any]
    # WIZ-59: a deposit screenshot gets this fixed answer instead of an admin call.
    fixed_answer: AdminAnswer | None = None


class ReplyWorker:
    """Claims due reply jobs and answers them (see the module docstring)."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        config: AutoReplyConfig,
        *,
        admin: AnswerSource,
        sender: ReplySender,
        availability: AvailabilityService | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.config = config
        self.admin = admin
        self.sender = sender
        self.availability = availability
        self.clock = clock

    async def run_once(self, limit: int = 10) -> int:
        """Claim up to `limit` due jobs and process them one by one. Returns how many."""
        claimed = await self.claim(limit)
        for job_id, attempts in claimed:
            try:
                await self.process(job_id, attempts)
            except Exception:
                logger.exception("auto-reply job crashed", extra={"reply_job_id": str(job_id)})
        return len(claimed)

    async def claim(self, limit: int = 10) -> list[tuple[uuid.UUID, int]]:
        """Mark up to `limit` due jobs running, with a lease; returns (id, attempts) pairs.

        Running jobs whose lease ran out (their worker went away) go back to queued first, or
        fail once they have used every attempt. Rows another worker holds are skipped (SKIP
        LOCKED), so a job is only ever claimed by one worker at a time.
        """
        now = self.clock()
        async with self.sessionmaker() as session, session.begin():
            expired = (
                select(ReplyJob)
                .where(
                    ReplyJob.status == ReplyJobStatus.RUNNING,
                    ReplyJob.lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
            for job in (await session.execute(expired)).scalars():
                job.lease_expires_at = None
                if job.attempts >= self.config.max_attempts:
                    job.status = ReplyJobStatus.FAILED
                    job.error = "worker stopped while answering; attempts used up"
                    job.finished_at = now
                else:
                    job.status = ReplyJobStatus.QUEUED
                    job.not_before = now
            due = (
                select(ReplyJob)
                .where(ReplyJob.status == ReplyJobStatus.QUEUED, ReplyJob.not_before <= now)
                .order_by(ReplyJob.not_before, ReplyJob.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            claimed = []
            for job in (await session.execute(due)).scalars():
                job.status = ReplyJobStatus.RUNNING
                job.attempts += 1
                job.lease_expires_at = now + timedelta(seconds=self.config.lease_seconds)
                claimed.append((job.id, job.attempts))
        return claimed

    async def process(self, job_id: uuid.UUID, attempts: int) -> None:
        """Answer one claimed job: filter, build the context, ask the admin, send."""
        started = time.monotonic()
        work = await self._prepare(job_id, attempts)
        if work is None:
            return
        log_extra = {
            "reply_job_id": str(job_id),
            "business_id": work.business_id,
            "conversation_id": str(work.conversation_id),
            "burst_size": len(work.burst),
            "attempt": attempts,
        }
        answer: AdminAnswer | None = work.fixed_answer
        error = ""
        if answer is None:
            try:
                answer = await self.admin.reply(work.body)
            except AdminUnavailable as exc:
                error = f"admin: {exc}"
        status = answer.status if answer else "unavailable"
        logger.info(
            "auto-reply answer received",
            extra={
                **log_extra,
                "answer_status": status,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        if answer is not None and answer.availability:
            await self._record_availability(work, answer.availability)
        if answer is not None and answer.guest_details:
            await self._record_guest_details(work, answer.guest_details)
        await self._decide(work, answer, error)

    async def _record_guest_details(self, work: _Work, details: dict[str, Any]) -> None:
        """Store what the admin read from the guest's messages (WIZ-75), latest wins. A bad
        body or a failure is logged (never the values) and never stops the reply."""
        try:
            read = GuestDetailsRead.model_validate(details)
            async with self.sessionmaker() as session:
                await GuestDetailsStore(session, work.business_id).record(
                    work.contact_id, read, through_message_id=work.burst[-1].id
                )
        except Exception:
            logger.warning(
                "auto-reply guest details not recorded",
                extra={"reply_job_id": str(work.job_id)},
                exc_info=True,
            )

    async def _record_availability(self, work: _Work, check: dict[str, Any]) -> None:
        """Keep the admin's availability check as the contact's last one (WIZ-47), for the
        Chats page. A failure is logged and never stops the reply."""
        if self.availability is None:
            return
        try:
            async with self.sessionmaker() as session:
                await self.availability.record_check(
                    session,
                    business_id=work.business_id,
                    contact_id=work.contact_id,
                    conversation_id=work.conversation_id,
                    check=check,
                )
        except Exception:
            logger.warning(
                "auto-reply availability check not recorded",
                extra={"reply_job_id": str(work.job_id)},
                exc_info=True,
            )

    # ----- Steps -----

    async def _prepare(self, job_id: uuid.UUID, attempts: int) -> _Work | None:
        """Load the job, apply the filters (finishing skipped jobs), and build the context.
        Returns None when there is nothing to ask the admin."""
        now = self.clock()
        async with self.sessionmaker() as session:
            job = await self._own(session, job_id, attempts)
            if job is None:
                return None
            message = (
                await session.execute(
                    select(Message).where(
                        Message.business_id == job.business_id, Message.id == job.message_id
                    )
                )
            ).scalar_one()
            reason = await self._skip_reason(session, job, message, now)
            if reason is not None:
                await self._finish(session, job, ReplyJobStatus.SKIPPED, skip_reason=reason)
                return None
            if not is_answerable(message):  # passed the filters: a deposit screenshot (WIZ-59)
                return _Work(
                    job_id=job.id,
                    attempts=attempts,
                    business_id=job.business_id,
                    conversation_id=job.conversation_id,
                    contact_id=job.contact_id,
                    message_id=job.message_id,
                    burst=[message],
                    body={},
                    fixed_answer=AdminAnswer(
                        status=DEPOSIT_ACK_STATUS, reply_text=self.config.deposit_ack_text
                    ),
                )
            burst = await self._burst(session, job, message, now)
            body = await self._body(session, job, burst)
            return _Work(
                job_id=job.id,
                attempts=attempts,
                business_id=job.business_id,
                conversation_id=job.conversation_id,
                contact_id=job.contact_id,
                message_id=job.message_id,
                burst=burst,
                body=body,
            )

    async def _own(
        self, session: AsyncSession, job_id: uuid.UUID, attempts: int
    ) -> ReplyJob | None:
        """The job, if this worker still holds it (running, same attempt)."""
        job = await session.get(ReplyJob, job_id, populate_existing=True)
        if job is None or job.status != ReplyJobStatus.RUNNING or job.attempts != attempts:
            return None
        return job

    async def _switch_reason(self, session: AsyncSession, job: ReplyJob) -> SkipReason | None:
        """disabled or paused when the switches say no, else None."""
        if not self.config.enabled:
            return SkipReason.DISABLED
        setting = await session.get(AutoReplySetting, job.business_id, populate_existing=True)
        if setting is None or not setting.enabled:
            return SkipReason.DISABLED
        paused = await session.scalar(
            select(Conversation.auto_reply_paused)
            .where(
                Conversation.business_id == job.business_id,
                Conversation.id == job.conversation_id,
            )
            .execution_options(populate_existing=True)
        )
        return SkipReason.PAUSED if paused else None

    async def _skip_reason(
        self, session: AsyncSession, job: ReplyJob, message: Message, now: datetime
    ) -> SkipReason | None:
        """Why this job gets no reply, or None to answer it."""
        reason = await self._switch_reason(session, job)
        if reason is not None:
            return reason
        if not is_answerable(message) and not await self._expects_deposit(
            session, job, message, now
        ):
            return SkipReason.UNSUPPORTED_TYPE
        if (now - utc(message.sent_at)).total_seconds() > self.config.max_age_seconds:
            return SkipReason.STALE
        if await self._has_newer_text_job(session, job, message):
            return SkipReason.SUPERSEDED
        sent_last_hour = await session.scalar(
            select(func.count(ReplyJob.id)).where(
                ReplyJob.business_id == job.business_id,
                ReplyJob.conversation_id == job.conversation_id,
                ReplyJob.outbound_message_id.is_not(None),
                ReplyJob.finished_at >= now - timedelta(hours=1),
            )
        )
        if (sent_last_hour or 0) >= self.config.max_per_conversation_per_hour:
            return SkipReason.RATE_LIMITED
        return None

    async def _expects_deposit(
        self, session: AsyncSession, job: ReplyJob, message: Message, now: datetime
    ) -> bool:
        """WIZ-59: whether this image or document is likely the deposit screenshot: the
        customer asked for a discount in the last DEPOSIT_WINDOW, we replied after that ask
        and before this message, and no deposit acknowledgement went out since the ask."""
        if message.type not in DEPOSIT_PROOF_TYPES:
            return False
        texts = (
            await session.execute(
                select(Message.text_body, Message.sent_at)
                .where(
                    Message.business_id == job.business_id,
                    Message.conversation_id == job.conversation_id,
                    Message.direction == MessageDirection.INBOUND,
                    Message.type.in_(ANSWERABLE_TYPES),
                    Message.sent_at >= now - DEPOSIT_WINDOW,
                    Message.sent_at <= message.sent_at,
                )
                .order_by(Message.sent_at.desc())
                .limit(50)
            )
        ).all()
        asked_at = next((at for text, at in texts if _DISCOUNT.search(text or "")), None)
        # WIZ-70: every price quote now asks for the deposit (no Book Now link), so one of
        # our replies asking for the screenshot also counts, discount or not.
        offered_at = await session.scalar(
            select(func.max(Message.sent_at)).where(
                Message.business_id == job.business_id,
                Message.conversation_id == job.conversation_id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.sent_at >= now - DEPOSIT_WINDOW,
                Message.sent_at <= message.sent_at,
                func.lower(Message.text_body).contains(DEPOSIT_REQUEST_PHRASE),
            )
        )
        if offered_at is not None and (asked_at is None or utc(offered_at) > utc(asked_at)):
            asked_at = offered_at
            replied = 1
        elif asked_at is None:
            return False
        else:
            replied = None
        if replied is None:
            replied = await session.scalar(
                select(func.count(Message.id)).where(
                    Message.business_id == job.business_id,
                    Message.conversation_id == job.conversation_id,
                    Message.direction == MessageDirection.OUTBOUND,
                    Message.sent_at > asked_at,
                    Message.sent_at <= message.sent_at,
                )
            )
        if not replied:
            return False
        acked = await session.scalar(
            select(func.count(ReplyJob.id)).where(
                ReplyJob.business_id == job.business_id,
                ReplyJob.conversation_id == job.conversation_id,
                ReplyJob.answer_status == DEPOSIT_ACK_STATUS,
                ReplyJob.outbound_message_id.is_not(None),
                ReplyJob.finished_at >= asked_at,
            )
        )
        return not acked

    async def _has_newer_text_job(
        self, session: AsyncSession, job: ReplyJob, message: Message
    ) -> bool:
        """Whether a later text message in the same chat has a job, with none of our messages
        in between (that job's burst then includes this message)."""
        later = or_(
            Message.sent_at > message.sent_at,
            and_(Message.sent_at == message.sent_at, Message.created_at > message.created_at),
        )
        stmt = (
            select(Message.sent_at)
            .join(
                ReplyJob,
                and_(
                    ReplyJob.business_id == Message.business_id, ReplyJob.message_id == Message.id
                ),
            )
            .where(
                ReplyJob.business_id == job.business_id,
                ReplyJob.conversation_id == job.conversation_id,
                ReplyJob.id != job.id,
                Message.type.in_(ANSWERABLE_TYPES),
                Message.text_body.is_not(None),
                later,
            )
            .order_by(Message.sent_at, Message.created_at)
            .limit(1)
        )
        newer_at = await session.scalar(stmt)
        if newer_at is None:
            return False
        between = await session.scalar(
            select(func.count(Message.id)).where(
                Message.business_id == job.business_id,
                Message.conversation_id == job.conversation_id,
                Message.direction == MessageDirection.OUTBOUND,
                later,
                Message.sent_at <= newer_at,
            )
        )
        return not between

    async def _burst(
        self, session: AsyncSession, job: ReplyJob, message: Message, now: datetime
    ) -> list[Message]:
        """The customer messages this job answers, oldest first: this one, plus the earlier
        ones whose jobs it superseded, back to the first message that was handled on its own
        (or had no job), within AUTO_REPLY_MAX_AGE_SECONDS and MAX_BURST_MESSAGES."""
        stmt = (
            select(Message, ReplyJob)
            .outerjoin(
                ReplyJob,
                and_(
                    ReplyJob.business_id == Message.business_id, ReplyJob.message_id == Message.id
                ),
            )
            .where(
                Message.business_id == job.business_id,
                Message.conversation_id == job.conversation_id,
                Message.direction == MessageDirection.INBOUND,
                Message.id != message.id,
                or_(
                    Message.sent_at < message.sent_at,
                    and_(
                        Message.sent_at == message.sent_at, Message.created_at < message.created_at
                    ),
                ),
                Message.sent_at >= now - timedelta(seconds=self.config.max_age_seconds),
            )
            .order_by(Message.sent_at.desc(), Message.created_at.desc())
            .limit(MAX_BURST_MESSAGES * 3)
        )
        burst = [message]
        for earlier, earlier_job in (await session.execute(stmt)).all():
            if earlier_job is None or earlier_job.skip_reason != SkipReason.SUPERSEDED:
                break
            if is_answerable(earlier):
                burst.append(earlier)
            if len(burst) >= MAX_BURST_MESSAGES:
                break
        burst.reverse()
        return burst

    async def _body(
        self, session: AsyncSession, job: ReplyJob, burst: list[Message]
    ) -> dict[str, Any]:
        """The POST /internal/replies body: the question, history, stage, summary, the stored
        guest details (WIZ-75) and whether
        this is the conversation's first reply (no outbound message yet, WIZ-42, or none since
        the AI history was cleared, WIZ-43)."""
        question = "\n".join(" ".join((m.text_body or "").split()) for m in burst)
        stage: str | None = None
        customer: dict[str, Any] | None = None
        guest: dict[str, Any] | None = None
        try:
            # WIZ-75: the guest's details stored against the chat, for the Guest details
            # section; the admin returns what this reply read, recorded before sending.
            guest = as_json(await GuestDetailsStore(session, job.business_id).get(job.contact_id))
            if self.config.stages_enabled:
                # Read-only: nothing on the reply path may write a stage (WIZ-39).
                stored = await session.scalar(
                    select(CustomerStage.stage).where(
                        CustomerStage.business_id == job.business_id,
                        CustomerStage.contact_id == job.contact_id,
                    )
                )
                stage = CustomerStageKey(stored or DEFAULT_STAGE).value
            if self.config.summary_enabled:
                row = await SummaryStore(session, job.business_id).get(job.contact_id)
                if row is not None:
                    customer = {
                        "data": row.data,
                        "summarised_through_message_id": (
                            str(row.summarised_through_message_id)
                            if row.summarised_through_message_id
                            else None
                        ),
                        "summarised_at": (
                            utc(row.summarised_at).isoformat() if row.summarised_at else None
                        ),
                        "model": row.model,
                        "admin_edited_fields": list(row.admin_edited_fields or []),
                    }
        except ContactNotFound:
            stage, customer, guest = None, None, None
        history = await recent_history(
            session,
            job.business_id,
            job.conversation_id,
            before_message_id=burst[0].id,
            limit=self.config.history_messages,
            max_age=timedelta(hours=self.config.history_max_age_hours),
        )
        # After an admin cleared the AI history (WIZ-43) the chat starts afresh, welcome
        # line included: only replies after the cutoff count.
        cutoff = await history_cutoff(session, job.business_id, job.conversation_id)
        outbound = await session.scalar(
            select(func.count(Message.id)).where(
                Message.business_id == job.business_id,
                Message.conversation_id == job.conversation_id,
                Message.direction == MessageDirection.OUTBOUND,
                *([Message.sent_at > cutoff] if cutoff is not None else []),
            )
        )
        last = await last_sent_text(session, job.business_id, job.conversation_id)
        body: dict[str, Any] = {
            "business_id": job.business_id,
            "conversation_id": str(job.conversation_id),
            "contact_id": str(job.contact_id),
            "message_ids": [str(m.id) for m in burst],
            "first_reply": not outbound,
            "question": question[:MAX_QUESTION_CHARS],
            "history": [
                {
                    "role": turn.role,
                    "text": turn.text,
                    "at": turn.sent_at.isoformat() if turn.sent_at else None,
                }
                for turn in history
            ],
            "stage": stage,
            "customer": customer,
            "guest_details": guest,
            # WIZ-80: never repeated back to back.
            "last_reply": last[:MAX_LAST_REPLY_CHARS],
        }
        # WIZ-47/49: the cached MeruSync units and rates, when the business has a property.
        # The admin decides whether the message is about availability, reads the dates and
        # works out which units are free and what they cost.
        if self.availability is not None and self.availability.config.units(job.business_id):
            body["availability"] = await self.availability.snapshot(session, job.business_id)
        return body

    async def _decide(self, work: _Work, answer: AdminAnswer | None, error: str) -> None:
        """Choose the answer, the fallback, a retry or the end; then send outside any
        database transaction and record what happened."""
        now = self.clock()
        status = answer.status if answer else "unavailable"
        async with self.sessionmaker() as session:
            job = await self._own(session, work.job_id, work.attempts)
            if job is None:
                return
            job.answer_status = status
            job.question_id = answer.question_id if answer else job.question_id
            final = ReplyJobStatus.SENT
            if status == HANDOFF_STATUS and answer is not None:
                text, kind = self.config.handoff_text, ReplyKind.HANDOFF
                if answer.greeting.strip():
                    text = f"{answer.greeting.strip()}\n\n{text}"
            elif status in REPLY_STATUSES and answer and answer.reply_text.strip():
                text, kind = answer.reply_text, ReplyKind.ANSWER
            elif status in FALLBACK_STATUSES:
                text, kind = self.config.fallback_text, ReplyKind.FALLBACK
                if answer and answer.greeting.strip():
                    text = f"{answer.greeting.strip()}\n\n{text}"
            elif work.attempts < self.config.max_attempts:
                backoff = self.config.retry_backoff_seconds * (2 ** (work.attempts - 1))
                job.status = ReplyJobStatus.QUEUED
                job.lease_expires_at = None
                job.error = error or f"answer status {status}"
                job.not_before = now + timedelta(seconds=backoff)
                await session.commit()
                logger.info(
                    "auto-reply retry queued",
                    extra={"reply_job_id": str(job.id), "attempt": work.attempts},
                )
                return
            else:
                job.error = error or f"answer status {status}"
                text, kind, final = (
                    self.config.fallback_text,
                    ReplyKind.FALLBACK,
                    ReplyJobStatus.FAILED,
                )
            if kind == ReplyKind.FALLBACK and await self._fallback_cooling_down(session, job):
                await self._finish(
                    session,
                    job,
                    ReplyJobStatus.FAILED
                    if final == ReplyJobStatus.FAILED
                    else ReplyJobStatus.SKIPPED,
                    skip_reason=SkipReason.FALLBACK_COOLDOWN,
                    error=job.error,
                )
                return
            # The switches again: turning auto-replies off stops a reply still being written.
            reason = await self._switch_reason(session, job)
            if reason is not None:
                await self._finish(session, job, ReplyJobStatus.SKIPPED, skip_reason=reason)
                return
            if kind == ReplyKind.HANDOFF:
                await self._pause_for_handoff(session, job, answer, now)
            # WIZ-80: whatever it is, never the same message twice in a row.
            last = await last_sent_text(session, job.business_id, job.conversation_id)
            if same_reply(text, last):
                await self._finish(
                    session,
                    job,
                    ReplyJobStatus.FAILED
                    if final == ReplyJobStatus.FAILED
                    else ReplyJobStatus.SKIPPED,
                    skip_reason=SkipReason.REPEATED,
                    error=job.error,
                )
                return
            job.lease_expires_at = now + timedelta(seconds=self.config.lease_seconds)
            await session.commit()
            reply = OutgoingReply(
                business_id=job.business_id,
                conversation_id=job.conversation_id,
                contact_id=job.contact_id,
                reply_to_message_id=job.message_id,
                text=text,
                kind=kind,
            )
        outbound_id: uuid.UUID | None = None
        send_error = ""
        try:
            outbound_id = await self.sender.send_reply(reply)
        except Exception as exc:
            send_error = f"send: {type(exc).__name__}: {exc}"
        async with self.sessionmaker() as session:
            job = await self._own(session, work.job_id, work.attempts)
            if job is None:
                return
            if outbound_id is None:
                await self._finish(session, job, ReplyJobStatus.FAILED, error=send_error)
                return
            job.reply_kind = kind
            job.outbound_message_id = outbound_id
            await self._finish(
                session, job, final, error=job.error if final == ReplyJobStatus.FAILED else None
            )
        if work.fixed_answer is None:
            await self._refresh_summary(work)

    async def _pause_for_handoff(
        self, session: AsyncSession, job: ReplyJob, answer: AdminAnswer | None, now: datetime
    ) -> None:
        """WIZ-77: pause the chat (handoff:<reason>) in the caller's transaction, before the
        handoff text is sent, so no other job of this chat answers in the meantime. The pause
        stays even if the send then fails: the customer still needs a person."""
        conversation = await session.scalar(
            select(Conversation).where(
                Conversation.business_id == job.business_id,
                Conversation.id == job.conversation_id,
            )
        )
        if conversation is None:
            return
        reason = handoff_reason(answer.handoff_reason if answer else None)
        await pause_conversation(session, conversation, reason, now)
        logger.info(
            "auto-replies paused: handoff",
            extra={
                "reply_job_id": str(job.id),
                "business_id": job.business_id,
                "conversation_id": str(job.conversation_id),
                "pause_reason": reason,
            },
        )

    async def _fallback_cooling_down(self, session: AsyncSession, job: ReplyJob) -> bool:
        """Whether the chat got the fallback within AUTO_REPLY_FALLBACK_COOLDOWN_MINUTES."""
        cutoff = self.clock() - timedelta(minutes=self.config.fallback_cooldown_minutes)
        recent = await session.scalar(
            select(func.count(ReplyJob.id)).where(
                ReplyJob.business_id == job.business_id,
                ReplyJob.conversation_id == job.conversation_id,
                ReplyJob.reply_kind == ReplyKind.FALLBACK,
                ReplyJob.outbound_message_id.is_not(None),
                ReplyJob.finished_at >= cutoff,
            )
        )
        return bool(recent)

    async def _refresh_summary(self, work: _Work) -> None:
        """Ask the admin to refresh the summary when due; failures are only logged."""
        if not self.config.summary_enabled:
            return
        try:
            await self.admin.refresh_summary(
                str(work.contact_id),
                {
                    "business_id": work.business_id,
                    "conversation_id": str(work.conversation_id),
                    "new_inbound": len(work.burst),
                },
            )
        except Exception:
            logger.warning(
                "auto-reply summary refresh request failed",
                extra={"reply_job_id": str(work.job_id)},
                exc_info=True,
            )

    async def _finish(
        self,
        session: AsyncSession,
        job: ReplyJob,
        status: ReplyJobStatus,
        *,
        skip_reason: SkipReason | None = None,
        error: str | None = None,
    ) -> None:
        job.status = status
        job.skip_reason = skip_reason
        job.error = error
        job.lease_expires_at = None
        job.finished_at = self.clock()
        await session.commit()
        logger.info(
            "auto-reply job finished",
            extra={
                "reply_job_id": str(job.id),
                "business_id": job.business_id,
                "status": status.value,
                "skip_reason": skip_reason.value if skip_reason else None,
                "answer_status": job.answer_status,
                "reply_kind": job.reply_kind.value if job.reply_kind else None,
            },
        )


async def reply_loop(worker: ReplyWorker, *, interval_seconds: float) -> None:
    """Run the worker until cancelled: straight on while there is work, else every interval."""
    while True:
        try:
            busy = await worker.run_once()
        except Exception:
            logger.exception("auto-reply worker failed")
            busy = 0
        if not busy:
            await asyncio.sleep(interval_seconds)
