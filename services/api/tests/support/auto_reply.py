"""Fakes and arrangers for the auto-reply tests (WIZ-40).

Purpose:
    The worker talks to the admin (answers, summary refreshes) and to WIZ-12's send service;
    both are faked here so the tests run without the admin, an LLM or the Graph API.
    FakeSender stores a real outbound message, as WIZ-12 will (save first, WIZ-28), so the
    messages API, history and rate limit see it.

How it is used:
    admin = FakeAdmin(); sender = FakeSender(sessionmaker, clock)
    worker = ReplyWorker(sessionmaker, config, admin=admin, sender=sender, clock=clock)
    Arrange chats with tests.support.conversations.add_conversation, then add_job() and
    enable() inside a session.

Contents:
    Clock: a settable clock for the worker.
    FakeAdmin: AnswerSource that records request bodies and returns queued answers.
    FakeSender: ReplySender that records replies and stores outbound messages (or fails).
    add_job(session, message, ...): a queued reply job for an inbound message.
    add_inbound(sessionmaker, conversation, text, sent_at): a later message and its job.
    enable(session, business_id, enabled): set the business switch.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.models import (
    AutoReplySetting,
    Message,
    MessageDirection,
    MessageStatus,
    ReplyJob,
    ReplyJobStatus,
    StoredMessageType,
)
from app.services.admin_client import AdminAnswer, AdminUnavailable
from app.services.auto_reply import OutgoingReply


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeAdmin:
    """Records every reply body and summary refresh; answers from `answers` in order (the
    last one repeats). An AdminUnavailable in the list is raised instead."""

    def __init__(self, *answers: AdminAnswer | Exception) -> None:
        self.answers: list[AdminAnswer | Exception] = list(answers) or [
            AdminAnswer(status="answered", reply_text="Yes, free parking.", question_id="q1")
        ]
        self.bodies: list[dict[str, Any]] = []
        self.refreshes: list[tuple[str, dict[str, Any]]] = []
        self.refresh_error: Exception | None = None

    async def reply(self, body: dict[str, Any]) -> AdminAnswer:
        self.bodies.append(body)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def refresh_summary(self, contact_id: str, body: dict[str, Any]) -> None:
        self.refreshes.append((contact_id, body))
        if self.refresh_error is not None:
            raise self.refresh_error


def unavailable(detail: str = "down") -> AdminUnavailable:
    """An AdminUnavailable for FakeAdmin's answer list."""
    return AdminUnavailable(detail)


class FakeSender:
    """Records each reply and stores it as an outbound message; `fail` makes sends raise."""

    def __init__(self, sessionmaker, clock: Clock) -> None:
        self.sessionmaker = sessionmaker
        self.clock = clock
        self.sent: list[OutgoingReply] = []
        self.fail: Exception | None = None

    async def send_reply(self, reply: OutgoingReply) -> uuid.UUID:
        if self.fail is not None:
            raise self.fail
        self.sent.append(reply)
        message_id = uuid.uuid4()
        async with self.sessionmaker() as session, session.begin():
            session.add(
                Message(
                    id=message_id,
                    business_id=reply.business_id,
                    conversation_id=reply.conversation_id,
                    direction=MessageDirection.OUTBOUND,
                    wa_message_id=f"wamid.out.{message_id.hex}",
                    type=StoredMessageType.TEXT,
                    text_body=reply.text,
                    raw_payload={},
                    sent_at=self.clock(),
                    status=MessageStatus.SENT,
                )
            )
        return message_id


async def add_job(
    session, message: Message, contact_id: uuid.UUID, not_before: datetime
) -> ReplyJob:
    """A queued reply job for an inbound message, as MessageStore makes one. Flushes."""
    job = ReplyJob(
        id=uuid.uuid4(),
        business_id=message.business_id,
        conversation_id=message.conversation_id,
        contact_id=contact_id,
        message_id=message.id,
        status=ReplyJobStatus.QUEUED,
        attempts=0,
        not_before=not_before,
    )
    session.add(job)
    await session.flush()
    return job


async def enable(session, business_id: str = "shop", enabled: bool = True) -> None:
    """Set the business's auto-reply switch. Flushes."""
    session.add(AutoReplySetting(business_id=business_id, enabled=enabled))
    await session.flush()


async def add_inbound(sessionmaker, conversation, text: str, sent_at: datetime) -> ReplyJob:
    """A later customer message in `conversation` with its queued job (due 5 s after it)."""
    from datetime import timedelta

    async with sessionmaker() as session:
        message = Message(
            id=uuid.uuid4(),
            business_id=conversation.business_id,
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            wa_message_id=f"wamid.{uuid.uuid4().hex}",
            type=StoredMessageType.TEXT,
            text_body=text,
            raw_payload={},
            sent_at=sent_at,
            status=MessageStatus.RECEIVED,
        )
        session.add(message)
        await session.flush()
        job = await add_job(
            session, message, conversation.contact_id, sent_at + timedelta(seconds=5)
        )
        await session.commit()
        return job
