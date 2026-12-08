"""Unit tests for room availability from iCal feeds (WIZ-47) on SQLite.

Purpose:
    Covers app.services.availability without the network: AVAILABILITY_SOURCES parsing, the
    iCal parser (MeruSync's one-night all-day events, guest names ignored, cancelled events,
    missing DTEND, the horizon), night ranges, the fetcher's retries and fixed error texts,
    the cache (last good copy kept, stale data, poll interval), contacts' last checks, the
    reply worker's snapshot and fallback, and that a feed URL never reaches a log line or a
    response.

How it is used:
    Run with `make test`. `sessionmaker` (tests/conftest.py) gives a migrated SQLite file;
    feeds are served by httpx.MockTransport.

Contents:
    test_*: one test per behaviour. Helpers: source(), provider(), service().
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.logging import configure_logging
from app.models import ReplyJobStatus, ReplyKind
from app.services.admin_client import AdminAnswer
from app.services.auto_reply import AutoReplyConfig, ReplyWorker
from app.services.availability import (
    AvailabilityConfig,
    AvailabilityService,
    FeedError,
    FeedSource,
    ICalAvailabilityProvider,
    night_ranges,
    parse_ical,
    parse_sources,
)
from tests.support.auto_reply import Clock, FakeAdmin, FakeSender, add_job, enable
from tests.support.conversations import T0, Msg, add_conversation

FIXTURE = (Path(__file__).parent / "fixtures" / "ical" / "merusync_property.ics").read_bytes()
SECRET_URL = "https://feeds.example.test/booknow/home/ical?sid=99999&otaid=1&ng=false&en=false"
TODAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=T0.tzinfo)


def source(key="room-1", scope="unit", url=SECRET_URL, business="shop") -> FeedSource:
    return FeedSource(
        business_id=business,
        key=key,
        unit=key.replace("-", " ").title(),
        ical_url=url,
        book_url=f"https://book.example.test/{key}",
        scope=scope,
    )


def provider(handler, attempts=3) -> ICalAvailabilityProvider:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ICalAvailabilityProvider(
        http, timeout=1, attempts=attempts, backoff_seconds=0, today=lambda: TODAY
    )


def service(sessionmaker, prov, sources, clock=None, **config) -> AvailabilityService:
    cfg = AvailabilityConfig(enabled=True, sources={"shop": sources}, **config)
    return AvailabilityService(sessionmaker, cfg, prov, clock=clock or Clock(NOW))


def ical(*events: str) -> bytes:
    body = "".join(f"BEGIN:VEVENT\r\nUID:{n}\r\n{e}END:VEVENT\r\n" for n, e in enumerate(events))
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\n{body}END:VCALENDAR\r\n".encode()


def day(text: str) -> date:
    return date.fromisoformat(text)


# ----- Config -----


def test_sources_parse_per_business_with_scopes():
    raw = (
        '{"default": [{"key": "property", "unit": "Grand Beach Villa", "scope": "property",'
        f' "ical_url": "{SECRET_URL}", "book_url": "https://book.example.test"}},'
        f' {{"key": "room-1", "unit": "Room 1", "room_code": "R1", "ical_url": "{SECRET_URL}"}}]}}'
    )
    [prop, room] = parse_sources(raw)["default"]
    assert (prop.scope, prop.unit, prop.book_url) == (
        "property",
        "Grand Beach Villa",
        "https://book.example.test",
    )
    assert (room.scope, room.room_code, room.book_url) == ("unit", "R1", None)
    assert SECRET_URL not in repr(prop)


@pytest.mark.parametrize(
    "raw, message",
    [
        ("not json", "not valid JSON"),
        ('{"default": {}}', "must be a list"),
        ('{"default": [{"key": "Bad Key", "unit": "x", "ical_url": "https://x"}]}', "key must"),
        ('{"default": [{"key": "a", "unit": "x", "ical_url": "ftp://x"}]}', "ical_url must"),
        (
            '{"default": [{"key": "a", "unit": "x", "ical_url": "https://x", "scope": "x"}]}',
            "scope",
        ),
        (
            '{"default": [{"key": "a", "unit": "x", "ical_url": "https://x"},'
            ' {"key": "a", "unit": "y", "ical_url": "https://y"}]}',
            "used twice",
        ),
    ],
)
def test_bad_sources_are_refused_without_quoting_urls(raw, message):
    with pytest.raises(ValueError, match=message) as info:
        parse_sources(raw)
    assert "https://" not in str(info.value)


def test_sources_are_only_read_when_the_feature_is_on():
    off = Settings(availability_enabled=False, availability_sources=SecretStr("not json"))
    assert AvailabilityConfig.from_settings(off).sources == {}
    with pytest.raises(ValueError):
        AvailabilityConfig.from_settings(
            Settings(availability_enabled=True, availability_sources=SecretStr("not json"))
        )


# ----- Parsing -----


def test_merusync_feed_gives_one_night_per_event():
    nights, count = parse_ical(FIXTURE, today=TODAY)
    assert count == 4
    assert sorted(nights) == [day("2026-12-11"), *(day(f"2026-12-{d}") for d in (20, 21, 22))]


def test_guest_names_are_never_read():
    nights, _ = parse_ical(
        ical(
            "DTSTART;VALUE=DATE:20261215\r\nDTEND;VALUE=DATE:20261217\r\n"
            "SUMMARY:Jane Guest\r\nDESCRIPTION:Jane Guest +447700900001\r\n"
        ),
        today=TODAY,
    )
    assert nights == {day("2026-12-15"), day("2026-12-16")}  # check-out morning not blocked


def test_cancelled_transparent_and_open_ended_events():
    nights, count = parse_ical(
        ical(
            "DTSTART;VALUE=DATE:20261215\r\nDTEND;VALUE=DATE:20261216\r\nSTATUS:CANCELLED\r\n",
            "DTSTART;VALUE=DATE:20261216\r\nDTEND;VALUE=DATE:20261217\r\nTRANSP:TRANSPARENT\r\n",
            "DTSTART;VALUE=DATE:20261218\r\n",
            "DTSTART;VALUE=DATE:20261219\r\nDURATION:P2D\r\n",
            "DTSTART:20261225T150000Z\r\nDTEND:20261226T110000Z\r\n",
        ),
        today=TODAY,
    )
    assert count == 5
    assert sorted(nights) == [
        day("2026-12-18"),
        day("2026-12-19"),
        day("2026-12-20"),
        day("2026-12-25"),
    ]


def test_old_and_far_nights_are_dropped():
    nights, _ = parse_ical(
        ical(
            "DTSTART;VALUE=DATE:20261101\r\nDTEND;VALUE=DATE:20261102\r\n",
            "DTSTART;VALUE=DATE:20280301\r\nDTEND;VALUE=DATE:20280302\r\n",
        ),
        today=TODAY,
        horizon_days=400,
    )
    assert nights == set()


@pytest.mark.parametrize("body", [b"<html>Login</html>", b"BEGIN:VEVENT\r\nEND:VEVENT\r\n"])
def test_something_that_is_not_a_calendar_is_refused(body):
    with pytest.raises(FeedError, match="not a valid iCal calendar"):
        parse_ical(body, today=TODAY)


def test_night_ranges_merge_runs():
    nights = [day("2026-12-22"), day("2026-12-20"), day("2026-12-21"), day("2026-12-11")]
    assert night_ranges(nights) == [
        ["2026-12-11", "2026-12-12"],
        ["2026-12-20", "2026-12-23"],
    ]
    assert night_ranges([]) == []


# ----- Fetching -----


async def test_fetch_retries_a_timeout_then_succeeds():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, content=FIXTURE)

    result = await provider(handler).fetch(source())
    assert len(calls) == 2
    assert result.event_count == 4


async def test_fetch_does_not_retry_a_404_and_hides_the_url():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(404)

    with pytest.raises(FeedError) as info:
        await provider(handler).fetch(source())
    assert len(calls) == 1
    assert str(info.value) == "HTTP 404"


async def test_fetch_gives_up_after_the_attempts():
    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(FeedError) as info:
        await provider(handler, attempts=2).fetch(source())
    assert str(info.value) == "request failed (ConnectError)"
    assert "example.test" not in str(info.value)


# ----- The cache -----


async def test_refresh_stores_nights_and_keeps_the_last_good_copy(sessionmaker):
    state = {"ok": True}

    def handler(request):
        return httpx.Response(200, content=FIXTURE) if state["ok"] else httpx.Response(503)

    clock = Clock(NOW)
    svc = service(sessionmaker, provider(handler, attempts=1), [source()], clock)
    assert await svc.refresh() == 1

    state["ok"] = False
    clock.now += timedelta(minutes=10)
    assert await svc.refresh() == 0
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    [feed] = snap["feeds"]
    assert feed["status"] == "error"
    assert feed["last_error"] == "HTTP 503"
    assert feed["blocked"] == [["2026-12-11", "2026-12-12"], ["2026-12-20", "2026-12-23"]]
    assert feed["age_seconds"] == 600
    assert (feed["stale"], snap["status"]) == (False, "ok")

    clock.now += timedelta(minutes=25)  # 35 minutes since the last good fetch
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    assert (snap["feeds"][0]["stale"], snap["status"]) == (True, "stale")


async def test_refresh_waits_for_the_poll_interval(sessionmaker):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=FIXTURE)

    clock = Clock(NOW)
    svc = service(sessionmaker, provider(handler), [source()], clock, poll_seconds=300)
    await svc.refresh()
    clock.now += timedelta(minutes=2)
    await svc.refresh()
    assert len(calls) == 1
    await svc.refresh(force=True)
    clock.now += timedelta(minutes=5)
    await svc.refresh()
    assert len(calls) == 3


async def test_a_never_fetched_feed_makes_the_snapshot_unavailable(sessionmaker):
    svc = service(
        sessionmaker, provider(lambda r: httpx.Response(200, content=FIXTURE)), [source()]
    )
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
        other = await svc.snapshot(session, "other-business")
    assert snap["status"] == "unavailable"
    assert snap["feeds"][0]["status"] == "never"
    assert other["status"] == "not_configured"
    assert other["feeds"] == []


async def test_feed_urls_never_reach_logs_or_snapshots(sessionmaker, caplog):
    configure_logging("debug")
    caplog.set_level(logging.DEBUG)

    def handler(request):
        return (
            httpx.Response(500)
            if "room-2" in str(request.url)
            else httpx.Response(200, content=FIXTURE)
        )

    sources = [source(), source("room-2", url=SECRET_URL + "&room-2")]
    svc = service(sessionmaker, provider(handler, attempts=1), sources)
    await svc.refresh()
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    assert "sid=99999" not in caplog.text
    assert "feeds.example.test" not in caplog.text
    assert "sid=99999" not in str(snap)
    configure_logging("info")


# ----- Checks and the reply worker -----


async def test_a_check_is_kept_per_contact_and_replaced(sessionmaker):
    svc = service(sessionmaker, provider(lambda r: httpx.Response(200, content=FIXTURE)), [])
    async with sessionmaker() as session:
        conversation, _, _ = await add_conversation(session, business_id="shop", messages=[])
        await session.commit()
        contact = conversation.contact_id
        await svc.record_check(
            session,
            business_id="shop",
            contact_id=contact,
            conversation_id=conversation.id,
            check={"status": "dates_needed"},
        )
        row = await svc.record_check(
            session,
            business_id="shop",
            contact_id=contact,
            conversation_id=conversation.id,
            check={
                "status": "free",
                "check_in": "2026-12-12",
                "check_out": "2026-12-14",
                "free_units": ["Room 1"],
                "taken_units": ["Room 2"],
                "nights": 2,
                "party_size": 3,
                "data_age_seconds": 120,
                "guest_text": "never kept",
            },
        )
        assert row is not None
        assert (
            await svc.record_check(
                session,
                business_id="shop",
                contact_id=contact,
                conversation_id=None,
                check={"status": "made-up"},
            )
            is None
        )
        last = await svc.last_check(session, "shop", contact)
        assert await svc.last_check(session, "other", contact) is None
    assert last is not None
    assert (last.status, last.check_in, last.check_out) == (
        "free",
        day("2026-12-12"),
        day("2026-12-14"),
    )
    assert last.result["free_units"] == ["Room 1"]
    assert "guest_text" not in last.result


async def _availability_chat(sessionmaker, text):
    async with sessionmaker() as session:
        conversation, rows, _ = await add_conversation(
            session, business_id="shop", messages=[Msg(0, text)]
        )
        await add_job(session, rows[0], conversation.contact_id, rows[0].sent_at)
        await enable(session, "shop", True)
        await session.commit()
    return conversation


async def test_worker_sends_the_snapshot_and_records_the_check(sessionmaker):
    conversation = await _availability_chat(sessionmaker, "Is a room free 12-14 Dec?")
    clock = Clock(T0 + timedelta(minutes=1))
    svc = service(
        sessionmaker, provider(lambda r: httpx.Response(200, content=FIXTURE)), [source()], clock
    )
    await svc.refresh()
    check = {"status": "free", "check_in": "2026-12-12", "check_out": "2026-12-14"}
    admin = FakeAdmin(
        AdminAnswer(status="answered", reply_text="Room 1 is free.", availability=check)
    )
    worker = ReplyWorker(
        sessionmaker,
        AutoReplyConfig(enabled=True),
        admin=admin,
        sender=FakeSender(sessionmaker, clock),
        availability=svc,
        clock=clock,
    )
    await worker.run_once()
    [body] = admin.bodies
    assert body["availability"]["status"] == "ok"
    assert body["availability"]["feeds"][0]["key"] == "room-1"
    async with sessionmaker() as session:
        last = await svc.last_check(session, "shop", conversation.contact_id)
    assert last is not None and last.status == "free"


async def test_worker_leaves_availability_out_without_feeds(sessionmaker):
    await _availability_chat(sessionmaker, "Is a room free 12-14 Dec?")
    clock = Clock(T0 + timedelta(minutes=1))
    svc = service(sessionmaker, provider(lambda r: httpx.Response(200)), [], clock)
    admin = FakeAdmin()
    worker = ReplyWorker(
        sessionmaker,
        AutoReplyConfig(enabled=True),
        admin=admin,
        sender=FakeSender(sessionmaker, clock),
        availability=svc,
        clock=clock,
    )
    await worker.run_once()
    assert "availability" not in admin.bodies[0]


async def test_unconfirmed_availability_sends_the_fallback(sessionmaker):
    await _availability_chat(sessionmaker, "Free on 12 Dec?")
    clock = Clock(T0 + timedelta(minutes=1))
    sender = FakeSender(sessionmaker, clock)
    config = AutoReplyConfig(enabled=True)
    worker = ReplyWorker(
        sessionmaker,
        config,
        admin=FakeAdmin(AdminAnswer(status="availability_unconfirmed")),
        sender=sender,
        clock=clock,
    )
    await worker.run_once()
    assert sender.sent[0].text == config.fallback_text
    assert sender.sent[0].kind == ReplyKind.FALLBACK
    async with sessionmaker() as session:
        from sqlalchemy import select

        from app.models import ReplyJob

        job = (await session.execute(select(ReplyJob))).scalar_one()
    assert job.status == ReplyJobStatus.SENT
