"""Unit tests for room availability and rates from MeruSync's Book Now endpoint (WIZ-49)
on SQLite.

Purpose:
    Covers app.services.availability without the network: AVAILABILITY_PROPERTIES parsing,
    the GetAvailableRooms parser on a recorded response (taken nights per room, nightly rates
    from InvoiceAddons, the departure-day "0.00", nights MeruSync left out, the Full House
    rule, changed response shapes), night ranges, the fetcher's request body, retries and
    fixed error texts, the cache (last good copy kept, stale data, poll interval), contacts'
    last checks with prices, and the reply worker's snapshot and fallback.

How it is used:
    Run with `make test`. `sessionmaker` (tests/conftest.py) gives a migrated SQLite file;
    the endpoint is served by httpx.MockTransport from tests/fixtures/merusync/.

Contents:
    test_*: one test per behaviour. Helpers: prop(), provider(), service(), response().
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.models import Conversation, ReplyJobStatus, ReplyKind
from app.services.admin_client import AdminAnswer
from app.services.auto_reply import AutoReplyConfig, ReplyWorker
from app.services.availability import (
    BOOK_NOW_URL,
    AvailabilityConfig,
    AvailabilityService,
    FeedError,
    MeruSyncBookNowProvider,
    PropertySource,
    UnitResult,
    night_ranges,
    parse_book_now,
    parse_properties,
)
from tests.support.auto_reply import Clock, FakeAdmin, FakeSender, add_job, enable
from tests.support.conversations import T0, Msg, add_conversation

# Recorded from Grand Beach Villa's Book Now page on 2026-12-08 for 14 to 21 Dec 2026 (see
# tests/fixtures/merusync/README.md).
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "merusync" / "get_available_rooms.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text())
FIRST, LAST = date(2026, 12, 14), date(2026, 12, 21)
TODAY = FIRST
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=T0.tzinfo)
ROOM_IDS = [23898, 23899, 23900, 23901, 23902, 23903, 24633]
CONFIG = {
    "shop": {
        "supplier_id": "12358",
        "book_url": "https://book.example.test/villa",
        "units": [
            *(
                {"key": f"room-{n}", "unit": f"Room {n}", "room_id": rid, "room_code": f"R{n}"}
                for n, rid in enumerate(ROOM_IDS, start=1)
            ),
            {
                "key": "full-house",
                "unit": "Full House",
                "room_id": 23904,
                "scope": "full_house",
                "covers": [f"room-{n}" for n in range(1, 7)],
            },
        ],
    }
}


def prop(business="shop", config=None) -> PropertySource:
    return parse_properties(json.dumps({business: (config or CONFIG)["shop"]}))[business]


def response(data=None) -> httpx.Response:
    return httpx.Response(200, json=FIXTURE if data is None else data)


def provider(handler, attempts=3, horizon=7) -> MeruSyncBookNowProvider:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return MeruSyncBookNowProvider(
        http,
        timeout=1,
        attempts=attempts,
        backoff_seconds=0,
        horizon_days=horizon,
        today=lambda: TODAY,
    )


def service(sessionmaker, prov, property_=None, clock=None, **config) -> AvailabilityService:
    props = {"shop": property_ or prop()} if property_ is not False else {}
    cfg = AvailabilityConfig(enabled=True, properties=props, **config)
    return AvailabilityService(sessionmaker, cfg, prov, clock=clock or Clock(NOW))


def day(text: str) -> date:
    return date.fromisoformat(text)


def nights(*days: int) -> set[date]:
    return {date(2026, 12, d) for d in days}


def parsed(data=None) -> dict:
    return parse_book_now(FIXTURE if data is None else data, prop(), first=FIRST, last=LAST)


def edit(change) -> dict:
    """A copy of the fixture with its (doubly encoded) room details changed by `change`."""
    data = copy.deepcopy(FIXTURE)
    detail = json.loads(data["lstBookNowRoomDetail"])
    change(detail)
    data["lstBookNowRoomDetail"] = json.dumps(detail)
    return data


def room(detail: dict, name: str) -> dict:
    return next(r for r in detail["BookNowRoomRatePlanDetails"] if r["RoomName"] == name)


# ----- Config -----


def test_properties_parse_per_business():
    p = prop()
    assert (p.supplier_id, p.book_url) == ("12358", "https://book.example.test/villa")
    assert [u.key for u in p.units][:2] == ["room-1", "room-2"]
    house = p.units[-1]
    assert (house.scope, house.room_id, len(house.covers)) == ("full_house", 23904, 6)
    by_name = parse_properties(
        '{"b": {"supplier_id": 1, "units": [{"key": "r", "unit": "Room 3"}]}}'
    )["b"]
    assert (by_name.supplier_id, by_name.units[0].room_name) == ("1", "Room 3")


@pytest.mark.parametrize(
    "raw, message",
    [
        ("not json", "not valid JSON"),
        ('{"default": []}', "must be an object"),
        ('{"default": {"supplier_id": "x", "units": []}}', "supplier_id"),
        ('{"default": {"supplier_id": "1", "units": []}}', "non-empty list"),
        ('{"default": {"supplier_id": "1", "units": [{"key": "Bad", "unit": "x"}]}}', "key must"),
        (
            '{"default": {"supplier_id": "1", "units": [{"key": "a", "unit": "x", "scope": "x"}]}}',
            "scope",
        ),
        (
            '{"default": {"supplier_id": "1", "units": [{"key": "a", "unit": "x"},'
            ' {"key": "a", "unit": "y"}]}}',
            "used twice",
        ),
        (
            '{"default": {"supplier_id": "1", "units": [{"key": "a", "unit": "x",'
            ' "scope": "full_house", "covers": ["zz"]}]}}',
            "covers unknown",
        ),
        (
            '{"default": {"supplier_id": "1", "units": [{"key": "a", "unit": "x",'
            ' "book_url": "ftp://x"}]}}',
            "book_url must",
        ),
    ],
)
def test_bad_properties_are_refused(raw, message):
    with pytest.raises(ValueError, match=message):
        parse_properties(raw)


def test_properties_are_only_read_when_the_feature_is_on():
    off = Settings(availability_enabled=False, availability_properties="not json")
    assert AvailabilityConfig.from_settings(off).properties == {}
    with pytest.raises(ValueError):
        AvailabilityConfig.from_settings(
            Settings(availability_enabled=True, availability_properties="not json")
        )


def test_merusync_is_polled_every_15_minutes_and_tolerates_one_failed_poll():
    """WIZ-63: the stale limit stays above two poll intervals plus the loop's minute."""
    cfg = AvailabilityConfig.from_settings(Settings(availability_enabled=False))
    assert (cfg.poll_seconds, cfg.stale_minutes) == (900, 45)
    assert cfg.stale_minutes * 60 > 2 * (cfg.poll_seconds + 60)
    assert AvailabilityConfig().poll_seconds == cfg.poll_seconds
    assert AvailabilityConfig().stale_minutes == cfg.stale_minutes


# ----- Parsing -----


def test_recorded_response_gives_taken_nights_per_room():
    units = parsed()
    assert all(isinstance(u, UnitResult) for u in units.values())
    # Room 3 is booked 16 to 18 Dec; the 20th is taken everywhere a Full House booking
    # zeroed the allocation (Rooms 1 to 6), and Room 7 has its own booking 18 to 20 Dec.
    assert units["room-3"].nights == nights(16, 17, 18, 20)
    assert units["room-1"].nights == nights(20)
    assert units["room-6"].nights == nights(14, 17, 18, 20)  # booked without a stop-sell
    assert units["room-7"].nights == nights(18, 19, 20)
    # The Full House has allocation 0 while any room is booked, and its own booking on the 20th.
    assert units["full-house"].nights == nights(14, 15, 16, 17, 18, 20)


def test_rates_come_from_the_accommodation_rows():
    units = parsed()
    room1 = units["room-1"]
    assert room1.rates[day("2026-12-14")] == 2596
    assert room1.rates[day("2026-12-19")] == 3432
    assert day("2026-12-21") not in room1.rates  # the departure key holds "0.00"
    assert (room1.adults_in_price, room1.max_adults, room1.extra_adult_price) == (2, 3, 500)
    assert (room1.max_capacity, units["full-house"].max_capacity) == (3, 18)  # WIZ-79
    assert room1.currency == "INR"
    assert units["room-4"].rates[day("2026-12-19")] == 4092
    assert units["full-house"].rates[day("2026-12-14")] == 15928
    assert units["full-house"].adults_in_price == 12


def test_nights_missing_from_the_response_are_taken():
    units = parse_book_now(FIXTURE, prop(), first=FIRST, last=date(2026, 12, 23))
    assert {day("2026-12-21"), day("2026-12-22")} <= units["room-1"].nights
    assert day("2026-12-21") not in units["room-1"].rates


def test_a_full_house_booking_blocks_rooms_1_to_6_but_not_room_7():
    def change(detail):
        # A Full House booking on the 15th that MeruSync did not zero the rooms for.
        night = room(detail, "Full House")["RateDetails"][1]
        night.update(TotalAllocation=1, Booked=1)

    units = parsed(edit(change))
    for n in range(1, 7):
        assert day("2026-12-15") in units[f"room-{n}"].nights
    assert day("2026-12-15") not in units["room-7"].nights


def test_a_booked_room_takes_the_full_house():
    def change(detail):
        house = room(detail, "Full House")
        for night in house["RateDetails"]:
            night.update(TotalAllocation=1, Booked=0)  # MeruSync did not zero it

    units = parsed(edit(change))
    assert day("2026-12-16") in units["full-house"].nights  # Room 3 is booked
    assert day("2026-12-19") not in units["full-house"].nights


def test_a_configured_room_missing_from_the_response_fails_alone():
    config = copy.deepcopy(CONFIG)
    config["shop"]["units"].append({"key": "room-9", "unit": "Room 9", "room_id": 1})
    units = parse_book_now(FIXTURE, prop(config=config), first=FIRST, last=LAST)
    assert isinstance(units["room-9"], FeedError)
    assert isinstance(units["room-1"], UnitResult)


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"something": "else"},
        {"lstBookNowRoomDetail": "not json"},
        {"lstBookNowRoomDetail": json.dumps({"BookNowRoomRatePlanDetails": "x"})},
        {"lstBookNowRoomDetail": json.dumps({"BookNowRoomRatePlanDetails": [{"RoomId": 23898}]})},
        edit(lambda d: room(d, "Room1")["RateDetails"][0].update(TotalAllocation="one")),
        edit(lambda d: room(d, "Room1")["RateDetails"][0].update(RateDate="soon")),
        edit(lambda d: d.update(InvoiceAddons="{broken")),
    ],
)
def test_a_changed_response_shape_is_an_error(data):
    with pytest.raises(FeedError, match="unexpected response"):
        parsed(data)


def test_night_ranges_merge_runs():
    assert night_ranges(
        [day("2026-12-12"), day("2026-12-11"), day("2026-12-14"), day("2026-12-12")]
    ) == [
        ["2026-12-11", "2026-12-13"],
        ["2026-12-14", "2026-12-15"],
    ]
    assert night_ranges([]) == []


# ----- Fetching -----


async def test_fetch_posts_one_request_for_the_horizon():
    bodies = []

    def handler(request):
        bodies.append((str(request.url), json.loads(request.content)))
        return response()

    result = await provider(handler).fetch(prop())
    assert bodies == [
        (
            BOOK_NOW_URL,
            {
                "Adult": 1,
                "Child": 0,
                "NoOfRooms": "1",
                "RoomId": 0,
                "SupplierId": "12358",
                "ArrivalDate": "2026-12-14",
                "DepartureDate": "2026-12-21",
            },
        )
    ]
    assert result["room-3"].nights == nights(16, 17, 18, 20)


async def test_fetch_retries_a_timeout_then_succeeds():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return response()

    result = await provider(handler).fetch(prop())
    assert len(calls) == 2
    assert isinstance(result["room-1"], UnitResult)


async def test_fetch_does_not_retry_a_404():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(404)

    with pytest.raises(FeedError) as info:
        await provider(handler).fetch(prop())
    assert len(calls) == 1
    assert str(info.value) == "HTTP 404"


async def test_fetch_gives_up_after_the_attempts():
    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(FeedError) as info:
        await provider(handler, attempts=2).fetch(prop())
    assert str(info.value) == "request failed (ConnectError)"


async def test_fetch_refuses_html():
    with pytest.raises(FeedError, match="unexpected response"):
        await provider(lambda r: httpx.Response(200, text="<html>")).fetch(prop())


# ----- The cache -----


async def test_refresh_stores_nights_and_rates_and_keeps_the_last_good_copy(sessionmaker):
    state = {"ok": True}

    def handler(request):
        return response() if state["ok"] else httpx.Response(503)

    clock = Clock(NOW)
    svc = service(sessionmaker, provider(handler, attempts=1), clock=clock)
    assert await svc.refresh() == 8

    state["ok"] = False
    clock.now += timedelta(minutes=16)  # one 15-minute poll later
    assert await svc.refresh() == 0
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    assert (snap["source"], snap["book_url"]) == ("merusync", "https://book.example.test/villa")
    feeds = {f["key"]: f for f in snap["feeds"]}
    room3 = feeds["room-3"]
    assert room3["status"] == "error"
    assert room3["last_error"] == "HTTP 503"
    assert room3["blocked"] == [["2026-12-16", "2026-12-19"], ["2026-12-20", "2026-12-21"]]
    assert room3["rates"]["2026-12-14"] == 2860
    assert (room3["currency"], room3["adults_in_price"], room3["extra_adult_price"]) == (
        "INR",
        2,
        500,
    )
    assert room3["book_url"] == "https://book.example.test/villa"
    assert feeds["full-house"]["scope"] == "full_house"
    assert room3["age_seconds"] == 960
    assert (room3["stale"], snap["status"]) == (False, "ok")

    clock.now += timedelta(minutes=16)  # WIZ-63: a second poll is due; one failure is tolerated
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    assert (snap["feeds"][0]["stale"], snap["status"]) == (False, "ok")

    clock.now += timedelta(minutes=24)  # 56 minutes since the last good fetch (stale after 45)
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    assert (snap["feeds"][0]["stale"], snap["status"]) == (True, "stale")


async def test_a_changed_shape_keeps_the_last_good_copy(sessionmaker):
    state = {"data": FIXTURE}
    clock = Clock(NOW)
    svc = service(sessionmaker, provider(lambda r: response(state["data"])), clock=clock)
    await svc.refresh()
    state["data"] = {"lstBookNowRoomDetail": "{}"}
    clock.now += timedelta(minutes=16)  # one 15-minute poll later
    assert await svc.refresh() == 0
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    room1 = snap["feeds"][0]
    assert (room1["status"], room1["last_error"]) == ("error", "unexpected response")
    assert room1["rates"]["2026-12-15"] == 2596
    async with sessionmaker() as session:
        from app.models import AvailabilityFeed

        row = await session.get(AvailabilityFeed, ("shop", "room-1"))
    assert row is not None and row.consecutive_failures == 1


async def test_refresh_waits_for_the_poll_interval(sessionmaker):
    calls = []

    def handler(request):
        calls.append(request)
        return response()

    clock = Clock(NOW)
    svc = service(sessionmaker, provider(handler), clock=clock, poll_seconds=300)
    await svc.refresh()
    clock.now += timedelta(minutes=2)
    await svc.refresh()
    assert len(calls) == 1  # one request for all eight units
    await svc.refresh(force=True)
    clock.now += timedelta(minutes=5)
    await svc.refresh()
    assert len(calls) == 3


async def test_a_never_fetched_unit_makes_the_snapshot_unavailable(sessionmaker):
    svc = service(sessionmaker, provider(lambda r: response()))
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
        other = await svc.snapshot(session, "other-business")
    assert snap["status"] == "unavailable"
    assert snap["feeds"][0]["status"] == "never"
    assert snap["feeds"][0]["rates"] == {}
    assert snap["known_until"] is None
    assert other["status"] == "not_configured"
    assert other["feeds"] == []


async def test_a_unit_missing_from_the_response_is_an_error_alone(sessionmaker):
    config = copy.deepcopy(CONFIG)
    config["shop"]["units"].append({"key": "room-9", "unit": "Room 9", "room_id": 1})
    svc = service(sessionmaker, provider(lambda r: response()), prop(config=config))
    assert await svc.refresh() == 8
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    feeds = {f["key"]: f for f in snap["feeds"]}
    assert feeds["room-9"]["last_error"] == "room not in the response"
    assert feeds["room-1"]["status"] == "ok"
    assert snap["status"] == "unavailable"


async def test_the_snapshot_has_capacities_and_the_last_known_night(sessionmaker):
    """WIZ-79: what the admin needs to size a party and never call unknown nights free."""
    svc = service(sessionmaker, provider(lambda r: response()), horizon_days=7)
    await svc.refresh()
    async with sessionmaker() as session:
        snap = await svc.snapshot(session, "shop")
    feeds = {f["key"]: f for f in snap["feeds"]}
    assert snap["known_until"] == "2026-12-21"
    assert (feeds["room-1"]["capacity"], feeds["room-7"]["capacity"]) == (3, 2)
    assert feeds["full-house"]["capacity"] == 18
    assert feeds["full-house"]["covers"] == [f"room-{n}" for n in range(1, 7)]
    assert feeds["room-1"]["covers"] == []


# ----- Checks and the reply worker -----


async def test_a_far_date_reply_is_a_normal_answer_that_does_not_pause_the_chat(sessionmaker):
    """WIZ-79: the check is kept as too_far_ahead and auto-replies stay on."""
    conversation = await _availability_chat(sessionmaker, "Free on 12 June?")
    clock = Clock(T0 + timedelta(minutes=1))
    svc = service(sessionmaker, provider(lambda r: response()), clock=clock)
    text = "I'll let someone from the team get back to you."
    check = {"status": "too_far_ahead", "check_in": "2027-06-12", "check_out": "2027-06-13"}
    sender = FakeSender(sessionmaker, clock)
    worker = ReplyWorker(
        sessionmaker,
        AutoReplyConfig(enabled=True),
        admin=FakeAdmin(AdminAnswer(status="answered", reply_text=text, availability=check)),
        sender=sender,
        availability=svc,
        clock=clock,
    )
    await worker.run_once()
    assert (sender.sent[0].text, sender.sent[0].kind) == (text, ReplyKind.ANSWER)
    async with sessionmaker() as session:
        last = await svc.last_check(session, "shop", conversation.contact_id)
        chat = await session.get(Conversation, conversation.id)
    assert last is not None and last.status == "too_far_ahead"
    assert chat is not None and not chat.auto_reply_paused


async def test_a_check_is_kept_per_contact_and_replaced(sessionmaker):
    svc = service(sessionmaker, provider(lambda r: response()), False)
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
                "prices": {"Room 1": 5192, "Room 2": "lots"},
                "currency": "INR",
                "price_from": False,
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
    assert (last.result["prices"], last.result["currency"]) == ({"Room 1": 5192}, "INR")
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
    svc = service(sessionmaker, provider(lambda r: response()), clock=clock)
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
    assert body["availability"]["feeds"][0]["rates"]["2026-12-14"] == 2596
    async with sessionmaker() as session:
        last = await svc.last_check(session, "shop", conversation.contact_id)
    assert last is not None and last.status == "free"


async def test_worker_leaves_availability_out_without_feeds(sessionmaker):
    await _availability_chat(sessionmaker, "Is a room free 12-14 Dec?")
    clock = Clock(T0 + timedelta(minutes=1))
    svc = service(sessionmaker, provider(lambda r: httpx.Response(200)), False, clock)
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
