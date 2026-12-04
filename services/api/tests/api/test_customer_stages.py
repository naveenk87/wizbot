"""API tests for customer stages (WIZ-39), on Postgres.

Covers the ticket's API acceptance: 401 without the key, enquirer by default with no row, PUT
sets the stage and writes one event (the same value writes none), check_out before check_in
is a 422, another business's contact is a 404 for every route, the stage and its history go
with the contact (ON DELETE CASCADE), and contact.stage in the conversations responses.

How it is used:
    Run with `make test-api`. Data is arranged with tests.support.conversations.

Contents:
    test_*: one test per behaviour.
"""

import pytest
from sqlalchemy import delete, func, select

from app.models import Contact, CustomerStage, CustomerStageEvent
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

pytestmark = pytest.mark.asyncio

ZERO = "00000000-0000-0000-0000-000000000000"
BODY = {"stage": "booked", "check_in": "2027-03-12", "check_out": "2027-03-15"}


async def _contact(db_session, business_id="shop", wa_id="447700900001"):
    conversation, _, _ = await add_conversation(db_session, business_id=business_id, wa_id=wa_id)
    await db_session.commit()
    return str(conversation.contact_id), str(conversation.id)


async def _count(db_session, model) -> int:
    return (await db_session.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/v1/contacts/{ZERO}/stage"),
        ("PUT", f"/v1/contacts/{ZERO}/stage"),
        ("GET", f"/v1/contacts/{ZERO}/stage/events"),
    ],
)
async def test_stage_routes_need_the_service_key(api_client, method, path):
    response = await api_client.request(method, path, json=BODY, headers={"X-Business-Id": "shop"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_default_is_enquirer_and_put_writes_one_event(auth_client, db_session):
    contact_id, _ = await _contact(db_session)
    url = f"/v1/contacts/{contact_id}/stage"
    got = (await auth_client.get(url)).json()
    assert (got["stage"], got["label"], got["source"]) == ("enquirer", "Enquirer", None)
    assert await _count(db_session, CustomerStage) == 0

    first = await auth_client.put(url, json={**BODY, "changed_by": "admin-1"})
    assert first.status_code == 200
    assert first.json()["stage"] == "booked"
    assert first.json()["check_in"] == "2027-03-12"
    again = await auth_client.put(url, json={**BODY, "changed_by": "admin-1"})
    assert again.status_code == 200
    assert await _count(db_session, CustomerStageEvent) == 1

    events = (await auth_client.get(f"{url}/events")).json()["items"]
    assert [(e["from_stage"], e["to_stage"], e["source"], e["changed_by"]) for e in events] == [
        ("enquirer", "booked", "admin", "admin-1")
    ]


async def test_check_out_before_check_in_is_422(auth_client, db_session):
    contact_id, _ = await _contact(db_session)
    response = await auth_client.put(
        f"/v1/contacts/{contact_id}/stage", json={**BODY, "check_out": "2027-03-01"}
    )
    assert response.status_code == 422


async def test_another_business_cannot_read_or_change_the_stage(auth_client, db_session):
    contact_id, _ = await _contact(db_session, business_id="rival")
    url = f"/v1/contacts/{contact_id}/stage"
    assert (await auth_client.get(url)).status_code == 404
    assert (await auth_client.put(url, json=BODY)).status_code == 404
    assert (await auth_client.get(f"{url}/events")).status_code == 404
    rival = auth_headers(business_id="rival")
    assert (await auth_client.get(url, headers=rival)).json()["stage"] == "enquirer"
    assert await _count(db_session, CustomerStage) == 0


async def test_stage_and_history_are_deleted_with_the_contact(auth_client, db_session):
    contact_id, _ = await _contact(db_session)
    await auth_client.put(f"/v1/contacts/{contact_id}/stage", json=BODY)
    assert await _count(db_session, CustomerStageEvent) == 1
    await db_session.execute(delete(Contact).where(Contact.id == contact_id))
    await db_session.commit()
    assert await _count(db_session, CustomerStage) == 0
    assert await _count(db_session, CustomerStageEvent) == 0


async def test_conversations_show_the_contact_stage(auth_client, db_session):
    booked_contact, booked_conv = await _contact(db_session, wa_id="447700900001")
    _, new_conv = await _contact(db_session, wa_id="447700900002")
    await auth_client.put(f"/v1/contacts/{booked_contact}/stage", json=BODY)
    items = (await auth_client.get("/v1/conversations")).json()["items"]
    stages = {i["id"]: i["contact"]["stage"] for i in items}
    assert stages == {booked_conv: "booked", new_conv: "enquirer"}
    one = (await auth_client.get(f"/v1/conversations/{booked_conv}")).json()
    assert one["contact"]["stage"] == "booked"


async def test_unparseable_body_is_a_documented_400(auth_client, app):
    """Schemathesis found it: a non-UTF-8 body is FastAPI's 400, so the route documents it."""
    response = await auth_client.put(
        f"/v1/contacts/{ZERO}/stage",
        content=b"\xff\x3e\x2e",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    put = app.openapi()["paths"]["/v1/contacts/{contact_id}/stage"]["put"]
    assert "400" in put["responses"]
