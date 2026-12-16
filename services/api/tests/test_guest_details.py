"""Unit tests for the guest details stored against the chat (WIZ-75), on a migrated SQLite
file: the merge, the store, the routes end to end, the cascade and the retention clean-up.

How it is used:
    Run with `make test` (part of the default pytest run).

Contents:
    test_*: one test per behaviour.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select, update

from app.api.privacy import render_privacy_policy
from app.main import create_app
from app.models import Contact, GuestDetails
from app.schemas.guest_details import GuestDetailsRead
from app.services.customer_summaries import purge_expired
from app.services.guest_details import ContactNotFound, GuestDetailsStore, as_json, merge_read
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

DEC_26, DEC_27, DEC_29 = date(2026, 12, 26), date(2026, 12, 27), date(2026, 12, 29)
EMPTY = {
    "name": None,
    "check_in": None,
    "check_out": None,
    "nights": None,
    "adults": None,
    "children": None,
    "party_size": None,
    "selected_rooms": [],
    "special_requests": [],
}


async def _contact(sessionmaker, business_id: str = "shop", wa_id: str = "447700900001"):
    async with sessionmaker() as session:
        conversation, _, _ = await add_conversation(session, business_id=business_id, wa_id=wa_id)
        await session.commit()
        return conversation.contact_id


def read(**values) -> GuestDetailsRead:
    return GuestDetailsRead.model_validate(values)


# ----- The merge -----


def test_the_conversation_from_the_ticket_keeps_the_latest_values():
    v = merge_read(EMPTY, read(name="Priya"))
    v = merge_read(v, read(check_in=DEC_26, nights=1, adults=2, children=1))
    assert (v["check_in"], v["check_out"], v["nights"]) == (DEC_26, DEC_27, 1)
    assert (v["adults"], v["children"], v["party_size"]) == (2, 1, 3)
    v = merge_read(v, read(check_in=DEC_27, nights=2))
    assert (v["check_in"], v["check_out"], v["nights"]) == (DEC_27, DEC_29, 2)
    v = merge_read(v, read(selected_rooms=["Room 2"], special_requests=["cot"]))
    assert v == {
        **EMPTY,
        "name": "Priya",
        "check_in": DEC_27,
        "check_out": DEC_29,
        "nights": 2,
        "adults": 2,
        "children": 1,
        "party_size": 3,
        "selected_rooms": ["Room 2"],
        "special_requests": ["cot"],
    }
    # Nothing read: nothing changes. An empty list read is the guest's whole list: cleared.
    assert merge_read(v, read()) == v
    assert merge_read(v, read(special_requests=[]))["special_requests"] == []


def test_dates_one_check_in_or_only_nights():
    stay = merge_read(EMPTY, read(check_in=DEC_26, check_out=DEC_29))
    assert stay["nights"] == 3
    assert merge_read(stay, read(check_in=DEC_26)) == stay  # the same date again
    moved = merge_read(stay, read(check_in=DEC_27))
    assert (moved["check_in"], moved["check_out"], moved["nights"]) == (DEC_27, None, None)
    longer = merge_read(stay, read(nights=5))  # "make it 5 nights"
    assert (longer["check_in"], longer["check_out"]) == (DEC_26, date(2026, 12, 31))
    assert merge_read(EMPTY, read(nights=2)) == EMPTY  # no check-in to count from


def test_a_new_total_that_doesnt_fit_the_split_clears_it():
    v = merge_read(EMPTY, read(adults=2, children=1))
    now_four = merge_read(v, read(party_size=4))
    assert (now_four["adults"], now_four["children"], now_four["party_size"]) == (None, None, 4)
    same = merge_read(v, read(party_size=3))
    assert (same["adults"], same["children"]) == (2, 1)


def test_locked_fields_never_change():
    v = {**EMPTY, "name": "Priya", "adults": 4, "check_in": DEC_26, "nights": 1}
    locked = ["name", "adults", "party_size", "check_in", "check_out", "nights"]
    after = merge_read(v, read(name="X", adults=1, children=0, check_in=DEC_27, nights=2), locked)
    assert {k: after[k] for k in locked} == {k: v[k] for k in locked}
    assert after["children"] == 0


def test_reads_are_validated():
    with pytest.raises(ValueError):
        read(nights=0)
    with pytest.raises(ValueError):
        read(special_requests=["x"] * 11)
    assert read(name="Priya", unexpected=1).name == "Priya"  # extra keys are ignored


# ----- The store -----


async def test_record_creates_merges_and_never_marks_edited(sessionmaker):
    contact_id = await _contact(sessionmaker)
    through = uuid.uuid4()
    async with sessionmaker() as session:
        store = GuestDetailsStore(session, "shop")
        assert await store.get(contact_id) is None
        row = await store.record(
            contact_id, read(name="Priya", check_in=DEC_26, nights=2), through_message_id=through
        )
        assert (row.name, row.check_out, row.nights) == ("Priya", date(2026, 12, 28), 2)
        assert row.admin_edited_fields == [] and row.updated_through_message_id == through
        row = await store.patch(contact_id, {"name": "Priya S", "special_requests": ["cot"]})
        assert row.admin_edited_fields == ["name", "special_requests"]
        row = await store.record(contact_id, read(name="P", special_requests=[], adults=2))
        assert (row.name, row.special_requests, row.adults) == ("Priya S", ["cot"], 2)
        assert as_json(row) == {
            "data": {
                **EMPTY,
                "name": "Priya S",
                "check_in": "2026-12-26",
                "check_out": "2026-12-28",
                "nights": 2,
                "adults": 2,
                "party_size": 2,
                "special_requests": ["cot"],
            },
            "admin_edited_fields": ["name", "special_requests"],
        }
        with pytest.raises(ValueError):
            await store.patch(contact_id, {"stage": "booked"})
        with pytest.raises(ContactNotFound):
            await store.record(uuid.uuid4(), read(adults=1))
        assert await store.delete(contact_id) is True
        assert await store.get(contact_id) is None


async def test_another_business_cannot_read_or_change(sessionmaker):
    contact_id = await _contact(sessionmaker)
    async with sessionmaker() as session:
        await GuestDetailsStore(session, "shop").record(contact_id, read(name="Priya"))
        rival = GuestDetailsStore(session, "rival")
        for call in (rival.get(contact_id), rival.delete(contact_id)):
            with pytest.raises(ContactNotFound):
                await call


async def test_details_go_with_the_contact_and_with_the_retention_purge(sessionmaker):
    gone = await _contact(sessionmaker, wa_id="447700900001")
    old = await _contact(sessionmaker, wa_id="447700900002")
    fresh = await _contact(sessionmaker, wa_id="447700900003")
    async with sessionmaker() as session:
        for contact_id in (gone, old, fresh):
            await GuestDetailsStore(session, "shop").record(contact_id, read(name="X"))
        await session.execute(delete(Contact).where(Contact.id == gone))
        long_ago = datetime.now(UTC) - timedelta(days=100)
        await session.execute(
            update(Contact).where(Contact.id == old).values(last_seen_at=long_ago)
        )
        await session.commit()
    await purge_expired(sessionmaker, retention_days=90)
    async with sessionmaker() as session:
        left = set((await session.execute(select(GuestDetails.contact_id))).scalars())
    assert left == {fresh}


def test_privacy_page_mentions_the_stay_details():
    page = render_privacy_policy(make_settings())
    assert "the rooms you chose" in page and "your stay details" in page


# ----- Routes end to end on SQLite -----


async def test_guest_detail_routes_work_on_sqlite(database_url, sessionmaker):
    contact_id = await _contact(sessionmaker)
    app = create_app(make_settings(database_url=database_url))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            url = f"/v1/contacts/{contact_id}/guest-details"
            missing = await client.get(url)
            assert missing.status_code == 404
            assert missing.json()["detail"] == "No guest details yet"

            patch = await client.patch(
                url, json={"name": "Priya", "check_in": "2026-12-26", "selected_rooms": ["R2"]}
            )
            assert patch.status_code == 200, patch.text
            got = (await client.get(url)).json()
            assert got["data"] == {
                **EMPTY,
                "name": "Priya",
                "check_in": "2026-12-26",
                "selected_rooms": ["R2"],
            }
            assert got["admin_edited_fields"] == ["name", "check_in", "selected_rooms"]
            assert (await client.patch(url, json={"nights": 0})).status_code == 422
            assert (await client.patch(url, json={"stage": "x"})).status_code == 422

            rival = auth_headers(business_id="rival")
            assert (await client.get(url, headers=rival)).status_code == 404
            assert (await client.delete(url)).status_code == 204
            assert (await client.get(url)).status_code == 404
            unknown = f"/v1/contacts/{uuid.uuid4()}/guest-details"
            assert (await client.delete(unknown)).status_code == 404
