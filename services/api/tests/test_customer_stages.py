"""Unit tests for customer stages (WIZ-39) on SQLite: the date rules, the hourly job, the store,
and the stage routes end to end on a migrated SQLite file.

The Postgres API tests in tests/api/test_customer_stages.py cover auth, tenant isolation and
the cascade on the real database; these keep the same code paths working on SQLite and cover
the date job in depth.

How it is used:
    Run with `make test` (part of the default pytest run).

Contents:
    test_*: one test per behaviour.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import delete, select

from app.config import Settings
from app.main import create_app
from app.models import (
    Contact,
    CustomerStage,
    CustomerStageEvent,
    CustomerStageKey,
    StageSource,
)
from app.services.customer_stages import (
    ContactNotFound,
    StageStore,
    advance_due,
    next_stage,
    today_in,
)
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

BOOKED = CustomerStageKey.BOOKED
STAYING = CustomerStageKey.STAYING
PAST = CustomerStageKey.PAST
ENQUIRER = CustomerStageKey.ENQUIRER
MAR_12 = date(2027, 3, 12)
MAR_15 = date(2027, 3, 15)


def _noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


# ----- The date rules -----


@pytest.mark.parametrize(
    ("stage", "today", "expected"),
    [
        (BOOKED, date(2027, 3, 11), None),
        (BOOKED, MAR_12, STAYING),
        (STAYING, MAR_15, None),  # still checking out today
        (STAYING, date(2027, 3, 16), PAST),
        (BOOKED, date(2027, 3, 20), PAST),  # both dates passed: straight to past
        (ENQUIRER, date(2027, 3, 20), None),
        (PAST, date(2027, 3, 20), None),
    ],
)
def test_next_stage_follows_the_dates(stage, today, expected):
    assert next_stage(stage, MAR_12, MAR_15, today) == expected


def test_next_stage_without_dates_changes_nothing():
    assert next_stage(BOOKED, None, None, date(2030, 1, 1)) is None
    assert next_stage(STAYING, None, None, date(2030, 1, 1)) is None
    # Only a check-in: moves to staying, never to past.
    assert next_stage(BOOKED, MAR_12, None, date(2030, 1, 1)) == STAYING
    assert next_stage(STAYING, MAR_12, None, date(2030, 1, 1)) is None


def test_today_in_uses_the_timezone_around_midnight():
    # 23:30 UTC on 11 March is 00:30 on 12 March in Paris, still 11 March in London (GMT).
    late = datetime(2027, 3, 11, 23, 30, tzinfo=UTC)
    assert today_in("Europe/London", late) == date(2027, 3, 11)
    assert today_in("Europe/Paris", late) == MAR_12
    # Naive datetimes are taken as UTC.
    assert today_in("UTC", datetime(2027, 3, 11, 23, 30)) == date(2027, 3, 11)


def test_unknown_timezone_fails_at_start_up():
    with pytest.raises(ValueError, match="unknown timezone"):
        Settings(customer_stage_timezone="Mars/Olympus")


# ----- Store and job on a migrated SQLite file -----


async def _contact(sessionmaker, business_id: str = "shop", wa_id: str = "447700900001"):
    async with sessionmaker() as session:
        conversation, _, _ = await add_conversation(session, business_id=business_id, wa_id=wa_id)
        await session.commit()
        return conversation.contact_id, conversation.id


async def _stage(sessionmaker, contact_id) -> CustomerStage | None:
    async with sessionmaker() as session:
        stmt = select(CustomerStage).where(CustomerStage.contact_id == contact_id)
        return (await session.execute(stmt)).scalars().first()


async def _events(sessionmaker, contact_id) -> list[CustomerStageEvent]:
    async with sessionmaker() as session:
        stmt = (
            select(CustomerStageEvent)
            .where(CustomerStageEvent.contact_id == contact_id)
            .order_by(CustomerStageEvent.at)
        )
        return list((await session.execute(stmt)).scalars())


async def test_new_contact_is_an_enquirer_with_no_row(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        view = await StageStore(session, "shop").get(contact_id)
    assert (view.stage, view.label, view.changed_at, view.source) == (
        ENQUIRER,
        "Enquirer",
        None,
        None,
    )
    assert await _stage(sessionmaker, contact_id) is None


async def test_set_writes_one_event_and_the_same_value_writes_none(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        store = StageStore(session, "shop")
        view, changed = await store.set(
            contact_id, BOOKED, check_in=MAR_12, check_out=MAR_15, changed_by="admin-1"
        )
        assert changed and view.stage == BOOKED and view.label == "Booked guest"
        _, changed = await store.set(contact_id, BOOKED, check_in=MAR_12, check_out=MAR_15)
        assert not changed
        # Dates alone change the row but are not a stage change.
        view, changed = await store.set(
            contact_id, BOOKED, check_in=MAR_12, check_out=date(2027, 3, 16)
        )
        assert changed and view.check_out == date(2027, 3, 16)
    events = await _events(sessionmaker, contact_id)
    assert [(e.from_stage, e.to_stage, e.source, e.changed_by) for e in events] == [
        (ENQUIRER, BOOKED, StageSource.ADMIN, "admin-1")
    ]


async def test_another_business_cannot_read_or_set(sessionmaker):
    contact_id, _ = await _contact(sessionmaker, business_id="shop")
    async with sessionmaker() as session:
        store = StageStore(session, "rival")
        with pytest.raises(ContactNotFound):
            await store.get(contact_id)
        with pytest.raises(ContactNotFound):
            await store.set(contact_id, BOOKED)
        with pytest.raises(ContactNotFound):
            await store.events(contact_id)
    assert await _stage(sessionmaker, contact_id) is None


async def test_check_out_before_check_in_is_refused(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        with pytest.raises(ValueError):
            await StageStore(session, "shop").set(
                contact_id, BOOKED, check_in=MAR_15, check_out=MAR_12
            )


async def test_acceptance_booked_stay_moves_on_by_schedule(sessionmaker):
    """Booked 12 to 15 March: Current occupant on the 12th, Past guest on the 16th."""
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        await StageStore(session, "shop").set(
            contact_id, BOOKED, check_in=MAR_12, check_out=MAR_15, changed_by="admin-1"
        )
    tz = "Europe/London"
    assert await advance_due(sessionmaker, timezone=tz, now=_noon(date(2027, 3, 11))) == 0
    assert await advance_due(sessionmaker, timezone=tz, now=_noon(MAR_12)) == 1
    row = await _stage(sessionmaker, contact_id)
    assert row is not None
    assert (row.stage, row.source, row.changed_by) == (STAYING, StageSource.SCHEDULE, None)
    assert await advance_due(sessionmaker, timezone=tz, now=_noon(MAR_15)) == 0
    assert await advance_due(sessionmaker, timezone=tz, now=_noon(date(2027, 3, 16))) == 1
    assert await advance_due(sessionmaker, timezone=tz, now=_noon(date(2027, 3, 17))) == 0
    events = await _events(sessionmaker, contact_id)
    assert [(e.from_stage, e.to_stage, e.source) for e in events] == [
        (ENQUIRER, BOOKED, StageSource.ADMIN),
        (BOOKED, STAYING, StageSource.SCHEDULE),
        (STAYING, PAST, StageSource.SCHEDULE),
    ]


async def test_job_moves_a_fully_past_booking_straight_to_past(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        await StageStore(session, "shop").set(contact_id, BOOKED, check_in=MAR_12, check_out=MAR_15)
    await advance_due(sessionmaker, timezone="UTC", now=_noon(date(2027, 4, 1)))
    events = await _events(sessionmaker, contact_id)
    assert [(e.from_stage, e.to_stage) for e in events][-1] == (BOOKED, PAST)
    assert len(events) == 2


async def test_job_leaves_stages_without_dates_alone(sessionmaker):
    booked, _ = await _contact(sessionmaker, wa_id="447700900001")
    staying, _ = await _contact(sessionmaker, wa_id="447700900002")
    async with sessionmaker() as session:
        store = StageStore(session, "shop")
        await store.set(booked, BOOKED)
        await store.set(staying, STAYING)
    assert await advance_due(sessionmaker, timezone="UTC", now=_noon(date(2030, 1, 1))) == 0


async def test_job_respects_the_timezone_around_midnight(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        await StageStore(session, "shop").set(contact_id, BOOKED, check_in=MAR_12, check_out=MAR_15)
    late = datetime(2027, 3, 11, 23, 30, tzinfo=UTC)
    assert await advance_due(sessionmaker, timezone="Europe/London", now=late) == 0
    assert await advance_due(sessionmaker, timezone="Europe/Paris", now=late) == 1


async def test_stage_goes_with_the_contact(sessionmaker):
    contact_id, _ = await _contact(sessionmaker)
    async with sessionmaker() as session:
        await StageStore(session, "shop").set(contact_id, BOOKED)
    async with sessionmaker() as session:
        await session.execute(delete(Contact).where(Contact.id == contact_id))
        await session.commit()
    assert await _stage(sessionmaker, contact_id) is None
    assert await _events(sessionmaker, contact_id) == []


def test_answer_path_never_writes_a_stage():
    """Only the stage routes and the date job import the writer: no reply/answer code does."""
    import pathlib

    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    writers = {
        p.relative_to(app_dir).as_posix()
        for p in app_dir.rglob("*.py")
        if any(name in p.read_text() for name in ("StageStore", "advance_due", "advance_loop"))
    }
    assert writers == {"api/customer_stages.py", "main.py", "services/customer_stages.py"}


# ----- Routes end to end on SQLite -----


async def test_stage_routes_work_on_sqlite(database_url, sessionmaker):
    contact_id, conversation_id = await _contact(sessionmaker)
    app = create_app(make_settings(database_url=database_url))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            url = f"/v1/contacts/{contact_id}/stage"
            got = (await client.get(url)).json()
            assert got == {
                "stage": "enquirer",
                "label": "Enquirer",
                "check_in": None,
                "check_out": None,
                "changed_at": None,
                "changed_by": None,
                "source": None,
            }
            conv = (await client.get(f"/v1/conversations/{conversation_id}")).json()
            assert conv["contact"]["stage"] == "enquirer"

            body = {
                "stage": "booked",
                "check_in": "2027-03-12",
                "check_out": "2027-03-15",
                "changed_by": "admin-1",
            }
            put = await client.put(url, json=body)
            assert put.status_code == 200, put.text
            assert put.json()["label"] == "Booked guest"
            assert put.json()["source"] == "admin"
            assert (await client.put(url, json=body)).status_code == 200

            bad = await client.put(url, json={**body, "check_out": "2027-03-11"})
            assert bad.status_code == 422
            assert (await client.put(url, json={"stage": "vip"})).status_code == 422
            assert (
                await client.put(url, json={"stage": "past", "source": "schedule"})
            ).status_code == 422

            events = (await client.get(f"{url}/events")).json()["items"]
            assert [(e["from_stage"], e["to_stage"], e["to_label"]) for e in events] == [
                ("enquirer", "booked", "Booked guest")
            ]
            listed = (await client.get("/v1/conversations")).json()["items"]
            assert listed[0]["contact"]["stage"] == "booked"

            missing = f"/v1/contacts/{uuid.uuid4()}/stage"
            assert (await client.get(missing)).status_code == 404
            rival = auth_headers(business_id="rival")
            assert (await client.get(url, headers=rival)).status_code == 404
            assert (await client.put(url, json=body, headers=rival)).status_code == 404
            assert (await client.get(f"{url}/events", headers=rival)).status_code == 404
            assert (await client.get(url, headers={"Authorization": ""})).status_code == 401
