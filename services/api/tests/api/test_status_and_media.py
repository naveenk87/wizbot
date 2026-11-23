"""WIZ-10 on Postgres: statuses move sent messages forward only, and inbound media is stored.

Purpose:
    The status and media rules over real HTTP and Postgres, with the Graph API faked.

How it is used:
    Run with `make test-api`. The `graph` fixture patches app.main.make_http_client to use
    FakeGraph, and settings point media at a temporary folder.

Contents:
    Out-of-order and repeated statuses, a failed status's error, an image downloaded and stored,
    and a failed download that keeps its message.
"""

import hashlib

import pytest
from sqlalchemy import select

from app.models import Media, MediaStatus, Message, MessageStatus, MessageStatusEvent
from tests.conftest import make_settings
from tests.support.graph import GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.messages import add_message
from tests.support.whatsapp import TEST_APP_SECRET, change_value, load_payload, signed_webhook

URL = "/webhooks/whatsapp"
SHOP_NUMBER = "1000000000000010"
WAMID = "wamid.OUTBOUND1"
IMAGE_ID = "1234567890123456"
JPEG = b"\xff\xd8\xff\xe0 postgres jpeg"


@pytest.fixture
def graph(monkeypatch):
    graph = FakeGraph()
    graph.add_media(IMAGE_ID, JPEG)
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    return graph


@pytest.fixture
def settings(test_database_url, tmp_path, graph):
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
        whatsapp_access_token=TOKEN,
        whatsapp_graph_base_url=GRAPH_BASE_URL,
        media_local_dir=str(tmp_path / "media"),
        media_download_backoff_seconds=0,
    )


def status_payload(status, *, at, errors=None):
    payload = load_payload("status_update", phone_number_id=SHOP_NUMBER, message_id=WAMID)
    [item] = change_value(payload)["statuses"]
    item.update(status=status, timestamp=str(at))
    if errors:
        item["errors"] = errors
    return payload


async def test_statuses_out_of_order_and_repeated(api_client, db_session):
    await add_message(db_session, wa_message_id=WAMID)
    await db_session.commit()

    for status, at in [("read", 300), ("delivered", 200), ("delivered", 200), ("sent", 100)]:
        response = await api_client.post(URL, **signed_webhook(status_payload(status, at=at)))
        assert response.status_code == 200

    db_session.expire_all()
    message = await db_session.scalar(select(Message))
    assert message.status == MessageStatus.READ
    events = (await db_session.scalars(select(MessageStatusEvent))).all()
    assert sorted((e.status, e.applied) for e in events) == [
        ("delivered", False),
        ("read", True),
        ("sent", False),
    ]


async def test_failed_status_keeps_error(api_client, db_session):
    await add_message(db_session, wa_message_id=WAMID)
    await db_session.commit()
    errors = [{"code": 131026, "title": "Message undeliverable"}]

    await api_client.post(URL, **signed_webhook(status_payload("failed", at=100, errors=errors)))

    db_session.expire_all()
    message = await db_session.scalar(select(Message))
    event = await db_session.scalar(select(MessageStatusEvent))
    assert (message.status, message.error_code, message.error_title) == (
        MessageStatus.FAILED,
        131026,
        "Message undeliverable",
    )
    assert (event.error_code, event.error_title) == (131026, "Message undeliverable")


async def test_inbound_image_is_downloaded_and_stored(api_client, db_session, settings):
    payload = load_payload("image_message", phone_number_id=SHOP_NUMBER)

    response = await api_client.post(URL, **signed_webhook(payload))

    assert response.status_code == 200
    message = await db_session.scalar(select(Message))
    media = await db_session.scalar(select(Media))
    assert media.message_id == message.id
    assert media.status == MediaStatus.STORED
    assert media.sha256 == hashlib.sha256(JPEG).hexdigest()
    assert media.size_bytes == len(JPEG)


async def test_failed_download_keeps_the_message(api_client, db_session, graph):
    graph.fail_lookup(500, 500, 500)
    payload = load_payload("image_message", phone_number_id=SHOP_NUMBER)

    await api_client.post(URL, **signed_webhook(payload))

    assert await db_session.scalar(select(Message)) is not None
    media = await db_session.scalar(select(Media))
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 3)
