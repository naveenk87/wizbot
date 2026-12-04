"""API tests for auto-replies (WIZ-40) on Postgres.

Purpose:
    What SQLite can't show: SELECT ... FOR UPDATE SKIP LOCKED gives a job to one worker only,
    even with two claiming at once; the unique message_id refuses a second job; jobs go with
    their conversation (cascade); a webhook delivery queues one job, twice delivered still one;
    and the switch routes need the service key and keep businesses apart.

How it is used:
    Run with `make test-api` (needs TEST_DATABASE_URL).

Contents:
    test_*: one test per behaviour.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import create_app
from app.models import Conversation, ReplyJob, ReplyJobStatus
from app.services.auto_reply import AutoReplyConfig, ReplyWorker
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.auto_reply import Clock, FakeAdmin, FakeSender, add_job, enable
from tests.support.conversations import T0, Msg, add_conversation
from tests.support.whatsapp import TEST_APP_SECRET, load_payload, signed_webhook


async def _chat(db_session, n: int = 1):
    conversation, rows, _ = await add_conversation(
        db_session, messages=[Msg(i, f"Question {i}") for i in range(n)]
    )
    jobs = [
        await add_job(db_session, r, conversation.contact_id, r.sent_at + timedelta(seconds=5))
        for r in rows
    ]
    await enable(db_session)
    await db_session.commit()
    return conversation, rows, jobs


async def _count(db_session) -> int:
    return await db_session.scalar(select(func.count(ReplyJob.id)))


async def test_skip_locked_gives_each_job_to_one_worker(test_database_url, db_session):
    await _chat(db_session, n=1)
    engine = create_async_engine(test_database_url)
    try:
        sm = async_sessionmaker(engine, expire_on_commit=False)
        clock = Clock(T0 + timedelta(minutes=3))
        config = AutoReplyConfig(enabled=True)
        workers = [
            ReplyWorker(sm, config, admin=FakeAdmin(), sender=FakeSender(sm, clock), clock=clock)
            for _ in range(2)
        ]
        first, second = await asyncio.gather(*(w.claim() for w in workers))
        assert sorted([len(first), len(second)]) == [0, 1]
    finally:
        await engine.dispose()


async def test_two_workers_answer_a_message_once(test_database_url, db_session):
    await _chat(db_session, n=1)
    engine = create_async_engine(test_database_url)
    try:
        sm = async_sessionmaker(engine, expire_on_commit=False)
        clock = Clock(T0 + timedelta(minutes=3))
        sender = FakeSender(sm, clock)
        config = AutoReplyConfig(enabled=True)
        workers = [
            ReplyWorker(sm, config, admin=FakeAdmin(), sender=sender, clock=clock) for _ in range(2)
        ]
        await asyncio.gather(*(w.run_once() for w in workers))
        assert len(sender.sent) == 1
    finally:
        await engine.dispose()


async def test_unique_message_id_refuses_a_second_job(db_session):
    conversation, [message], _ = await _chat(db_session)
    with pytest.raises(IntegrityError):
        await add_job(db_session, message, conversation.contact_id, T0)
    await db_session.rollback()


async def test_jobs_go_with_their_conversation(db_session):
    conversation, _, _ = await _chat(db_session, n=2)
    assert await _count(db_session) == 2
    await db_session.execute(delete(Conversation).where(Conversation.id == conversation.id))
    await db_session.commit()
    assert await _count(db_session) == 0


async def test_webhook_delivery_queues_one_job_even_when_delivered_twice(
    test_database_url, db_session
):
    settings = make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id="1000000000000010",
        whatsapp_business_id="shop",
        auto_reply_enabled=True,
        auto_reply_poll_interval_seconds=3600,
    )
    app = create_app(settings)

    payload = load_payload(
        "text_message", message_id=f"wamid.{uuid.uuid4().hex}", phone_number_id="1000000000000010"
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for _ in range(2):
                resp = await client.post("/webhooks/whatsapp", **signed_webhook(payload))
                assert resp.status_code == 200
        # The processor runs as a background task after the response.
        for _ in range(50):
            if await _count(db_session):
                break
            await asyncio.sleep(0.05)
    assert await _count(db_session) == 1
    job = await db_session.scalar(select(ReplyJob))
    assert job.status == ReplyJobStatus.QUEUED


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/auto-replies"),
        ("PUT", "/v1/auto-replies"),
        ("PUT", f"/v1/conversations/{uuid.uuid4()}/auto-reply"),
    ],
)
async def test_switch_routes_need_the_service_key(api_client, method, path):
    resp = await api_client.request(method, path, json={"enabled": True, "paused": True})
    assert resp.status_code == 401


async def test_pause_is_scoped_to_the_business(auth_client, db_session):
    conversation, _, _ = await _chat(db_session)
    url = f"/v1/conversations/{conversation.id}/auto-reply"
    other = await auth_client.put(
        url, json={"paused": True}, headers=auth_headers(business_id="cafe")
    )
    assert other.status_code == 404
    mine = await auth_client.put(url, json={"paused": True})
    assert mine.json() == {"conversation_id": str(conversation.id), "paused": True}
