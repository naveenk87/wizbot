"""API tests for customer summaries (WIZ-38), on Postgres.

Covers the ticket's API acceptance: 401 without the key, 404 before there is a summary, PUT
stores one, PATCH marks fields admin-edited and the next PUT keeps them, DELETE clears it,
another business's contact is a 404 for every route, and the summary goes with the contact
(ON DELETE CASCADE).

How it is used:
    Run with `make test-api`. Data is arranged with tests.support.conversations.

Contents:
    test_*: one test per behaviour.
"""

import pytest
from sqlalchemy import delete, func, select

from app.models import Contact, CustomerSummary
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

pytestmark = pytest.mark.asyncio

ZERO = "00000000-0000-0000-0000-000000000000"
DATA = {
    "name": "Priya",
    "travelling_from": "Manchester",
    "stay": {"check_in": "12 March", "check_out": "15 March", "nights": 3},
    "party": {"adults": 2, "children": 1, "notes": "child aged 6"},
    "special_requests": ["late check-in around 10pm"],
}


async def _contact(db_session, business_id="shop", wa_id="447700900001"):
    conversation, _, _ = await add_conversation(db_session, business_id=business_id, wa_id=wa_id)
    await db_session.commit()
    return str(conversation.contact_id)


async def _count(db_session) -> int:
    stmt = select(func.count()).select_from(CustomerSummary)
    return (await db_session.execute(stmt)).scalar_one()


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
async def test_summary_routes_need_the_service_key(api_client, method):
    response = await api_client.request(
        method,
        f"/v1/contacts/{ZERO}/summary",
        json={"data": {}},
        headers={"X-Business-Id": "shop"},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_put_patch_get_delete(auth_client, db_session):
    contact_id = await _contact(db_session)
    url = f"/v1/contacts/{contact_id}/summary"
    assert (await auth_client.get(url)).status_code == 404

    put = await auth_client.put(url, json={"data": DATA, "model": "anthropic:claude"})
    assert put.status_code == 200, put.text
    assert put.json()["data"]["stay"]["nights"] == 3

    patch = await auth_client.patch(url, json={"name": "Priya Shah"})
    assert patch.json()["admin_edited_fields"] == ["name"]
    again = await auth_client.put(url, json={"data": {**DATA, "name": "Bob"}})
    assert again.json()["data"]["name"] == "Priya Shah"
    assert (await auth_client.get(url)).json()["data"]["name"] == "Priya Shah"

    assert (await auth_client.delete(url)).status_code == 204
    assert (await auth_client.get(url)).status_code == 404
    assert await _count(db_session) == 0


async def test_another_business_cannot_read_or_change_the_summary(auth_client, db_session):
    contact_id = await _contact(db_session, business_id="rival")
    url = f"/v1/contacts/{contact_id}/summary"
    rival = auth_headers(business_id="rival")
    assert (await auth_client.put(url, json={"data": DATA}, headers=rival)).status_code == 200
    assert (await auth_client.get(url)).status_code == 404
    assert (await auth_client.put(url, json={"data": {}})).status_code == 404
    assert (await auth_client.patch(url, json={"name": "x"})).status_code == 404
    assert (await auth_client.delete(url)).status_code == 404
    assert (await auth_client.get(url, headers=rival)).json()["data"]["name"] == "Priya"


async def test_summary_is_deleted_with_the_contact(auth_client, db_session):
    contact_id = await _contact(db_session)
    await auth_client.put(f"/v1/contacts/{contact_id}/summary", json={"data": DATA})
    assert await _count(db_session) == 1
    await db_session.execute(delete(Contact).where(Contact.id == contact_id))
    await db_session.commit()
    assert await _count(db_session) == 0


async def test_oversized_summary_is_422(auth_client, db_session):
    contact_id = await _contact(db_session)
    url = f"/v1/contacts/{contact_id}/summary"
    response = await auth_client.put(url, json={"data": {"other_details": ["x" * 201]}})
    assert response.status_code == 422


async def test_unparseable_body_is_a_documented_400(auth_client):
    for method in ("PUT", "PATCH"):
        response = await auth_client.request(
            method,
            f"/v1/contacts/{ZERO}/summary",
            content=b"\xff\x3e\x2e",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
