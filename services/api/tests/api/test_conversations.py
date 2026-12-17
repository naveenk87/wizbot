"""API tests for the conversations, messages and media read API (WIZ-11), on Postgres.

Covers the ticket's acceptance criteria: auth (401), tenant isolation (another business's data
is a 404 or simply absent), stable non-overlapping pagination, search, the message response
shape with status, errors and media, signed media links that expire and can't be reused for
another file, and the routes' presence in the OpenAPI schema under their tags.

How it is used:
    Run with `make test-api`. Data is arranged with tests.support.conversations.

Contents:
    test_*: one test per behaviour.
"""

import time
from urllib.parse import parse_qs, urlsplit

import pytest

from app.models import MediaStatus, MessageDirection, MessageStatus, StoredMessageType
from app.services.media_links import MediaLinks
from tests.support.auth import auth_headers
from tests.support.conversations import Msg, add_conversation

pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings(settings, tmp_path):
    """The API test settings, with local media stored under a temporary folder."""
    return settings.model_copy(update={"media_local_dir": str(tmp_path / "media")})


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Business-Id": "shop"},
        auth_headers(token="wrong-token"),
        auth_headers(business_id=None),
        {"Authorization": "Basic dGVzdDp0ZXN0", "X-Business-Id": "shop"},
    ],
    ids=["nothing", "business-only", "wrong-key", "no-business", "basic-auth"],
)
@pytest.mark.parametrize(
    "path",
    [
        "/v1/conversations",
        "/v1/conversations/00000000-0000-0000-0000-000000000000",
        "/v1/conversations/00000000-0000-0000-0000-000000000000/messages",
        "/v1/media/00000000-0000-0000-0000-000000000000",
    ],
)
async def test_requests_without_valid_auth_get_401(api_client, path, headers):
    response = await api_client.get(path, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_no_service_keys_configured_refuses_everyone(app, api_client):
    app.state.settings = app.state.settings.model_copy(update={"api_service_keys": ""})
    response = await api_client.get("/v1/conversations", headers=auth_headers())
    assert response.status_code == 401


async def test_lists_only_the_callers_conversations_newest_first(auth_client, db_session):
    older, _, _ = await add_conversation(db_session, wa_id="447700900001", messages=[Msg(1)])
    newer, _, _ = await add_conversation(
        db_session, wa_id="447700900002", name="Ben", messages=[Msg(0), Msg(5, text="latest")]
    )
    other, _, _ = await add_conversation(db_session, business_id="rival", messages=[Msg(9)])
    await db_session.commit()

    response = await auth_client.get("/v1/conversations")

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["items"]] == [str(newer.id), str(older.id)]
    assert body["next_cursor"] is None
    first = body["items"][0]
    assert first["contact"] == {
        "id": first["contact"]["id"],
        "wa_id": "447700900002",
        "name": "Ben",
        "stage": "enquirer",  # WIZ-39: no stage set yet
    }
    assert first["last_message_at"] == "2026-11-01T09:05:00Z"
    assert first["last_message"]["text"] == "latest"
    assert first["last_message"]["direction"] == "inbound"
    assert first["last_message"]["status"] == "received"
    assert set(first) == {
        "id",
        "contact",
        "last_message_at",
        "last_message",
        "auto_reply_paused",
        "auto_reply_paused_reason",
        "auto_reply_paused_at",
        "history_cleared_at",
        "created_at",
    }

    rival = await auth_client.get("/v1/conversations", headers=auth_headers(business_id="rival"))
    assert [item["id"] for item in rival.json()["items"]] == [str(other.id)]


async def test_conversation_without_messages_has_no_preview(auth_client, db_session):
    conversation, _, _ = await add_conversation(db_session, messages=[])
    await db_session.commit()
    response = await auth_client.get(f"/v1/conversations/{conversation.id}")
    assert response.status_code == 200
    assert response.json()["last_message"] is None


async def test_another_business_conversation_is_404(auth_client, db_session):
    other, _, _ = await add_conversation(db_session, business_id="rival")
    await db_session.commit()

    for path in (f"/v1/conversations/{other.id}", f"/v1/conversations/{other.id}/messages"):
        response = await auth_client.get(path)
        assert response.status_code == 404, path
    own = await auth_client.get(
        f"/v1/conversations/{other.id}", headers=auth_headers(business_id="rival")
    )
    assert own.status_code == 200


async def test_conversation_pages_are_stable_and_do_not_overlap(auth_client, db_session):
    ids = []
    for n in range(7):
        # Pairs share last_message_at, so the id tie-breaker decides their order.
        conversation, _, _ = await add_conversation(
            db_session, wa_id=f"4477009000{n:02d}", messages=[Msg(n // 2)]
        )
        ids.append(conversation.id)
    await db_session.commit()

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        body = (await auth_client.get("/v1/conversations", params=params)).json()
        seen += [item["id"] for item in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert len(seen) == len(set(seen)) == 7
    everything = (await auth_client.get("/v1/conversations", params={"limit": 200})).json()
    assert [item["id"] for item in everything["items"]] == seen
    again = (await auth_client.get("/v1/conversations", params={"limit": 3})).json()
    assert [item["id"] for item in again["items"]] == seen[:3]


@pytest.mark.parametrize(
    ("q", "expected"),
    [("ana", ["Ana"]), ("SMI", ["Bea Smith"]), ("+44 7700 900002", ["Bea Smith"]), ("9000", None)],
)
async def test_search_by_name_or_number(auth_client, db_session, q, expected):
    await add_conversation(db_session, wa_id="447700900001", name="Ana")
    await add_conversation(db_session, wa_id="447700900002", name="Bea Smith", messages=[Msg(1)])
    await add_conversation(db_session, business_id="rival", wa_id="447700900003", name="Ana")
    await db_session.commit()

    body = (await auth_client.get("/v1/conversations", params={"q": q})).json()
    names = [item["contact"]["name"] for item in body["items"]]
    assert names == (expected or ["Bea Smith", "Ana"])


async def test_search_treats_wildcards_literally(auth_client, db_session):
    await add_conversation(db_session, name="Ana")
    await db_session.commit()
    body = (await auth_client.get("/v1/conversations", params={"q": "%"})).json()
    assert body["items"] == []


async def test_bad_cursor_is_400(auth_client, db_session):
    conversation, _, _ = await add_conversation(db_session, messages=[Msg(0), Msg(1)])
    await db_session.commit()
    assert (
        await auth_client.get("/v1/conversations", params={"cursor": "nope"})
    ).status_code == 400

    page = await auth_client.get(
        f"/v1/conversations/{conversation.id}/messages", params={"limit": 1}
    )
    cursor = page.json()["next_cursor"]
    # A cursor from the oldest-first list can't be used for newest-first, or for conversations.
    wrong_order = await auth_client.get(
        f"/v1/conversations/{conversation.id}/messages", params={"cursor": cursor, "order": "desc"}
    )
    assert wrong_order.status_code == 400
    wrong_list = await auth_client.get("/v1/conversations", params={"cursor": cursor})
    assert wrong_list.status_code == 400


async def test_message_shape_with_status_error_and_media(auth_client, db_session):
    conversation, messages, media = await add_conversation(
        db_session,
        messages=[
            Msg(0, text="Do you have size 9?"),
            Msg(
                1,
                text="Yes",
                direction=MessageDirection.OUTBOUND,
                status=MessageStatus.FAILED,
                error_code=131026,
                error_title="Message undeliverable",
            ),
            Msg(
                2,
                text="this one",
                type=StoredMessageType.IMAGE,
                media_status=MediaStatus.STORED,
                media_path="shop/2026/11/photo.jpg",
            ),
        ],
    )
    await db_session.commit()

    body = (await auth_client.get(f"/v1/conversations/{conversation.id}/messages")).json()

    assert [item["id"] for item in body["items"]] == [str(m.id) for m in messages]
    text, failed, image = body["items"]
    assert text == {
        "id": str(messages[0].id),
        "conversation_id": str(conversation.id),
        "direction": "inbound",
        "type": "text",
        "text": "Do you have size 9?",
        "sent_at": "2026-11-01T09:00:00Z",
        "status": "received",
        "status_updated_at": None,
        "error": None,
        "media": None,
        "reply": None,
        "auto_reply": False,
    }
    assert failed["direction"] == "outbound"
    assert failed["status"] == "failed"
    assert failed["error"] == {"code": 131026, "title": "Message undeliverable"}
    assert image["type"] == "image"
    assert image["media"] == {
        "id": str(media[0].id),
        "status": "stored",
        "mime_type": "image/jpeg",
        "filename": None,
        "size_bytes": 4,
    }
    # Nothing about where the file is stored, nor Meta's raw JSON, is exposed.
    assert "storage_path" not in image["media"]
    assert "raw_payload" not in image


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_message_pages_are_stable_and_do_not_overlap(auth_client, db_session, order):
    conversation, messages, _ = await add_conversation(
        db_session, messages=[Msg(n // 2, text=str(n)) for n in range(9)]
    )
    await add_conversation(db_session, wa_id="447700900099", messages=[Msg(0), Msg(1)])
    await db_session.commit()
    path = f"/v1/conversations/{conversation.id}/messages"

    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 4, "order": order, **({"cursor": cursor} if cursor else {})}
        body = (await auth_client.get(path, params=params)).json()
        seen += [item["id"] for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break

    times = {str(m.id): (m.sent_at, str(m.id)) for m in messages}
    expected = sorted(times, key=lambda i: times[i], reverse=order == "desc")
    assert seen == expected
    assert len(set(seen)) == 9


async def _arrange_stored_image(db_session, settings, *, business_id="shop", name="photo.jpg"):
    from pathlib import Path

    storage_path = f"{business_id}/2026/11/{name}"
    file = Path(settings.media_local_dir) / storage_path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"\xff\xd8\xff\xe0")
    _, _, media = await add_conversation(
        db_session,
        business_id=business_id,
        messages=[
            Msg(
                0,
                type=StoredMessageType.IMAGE,
                media_status=MediaStatus.STORED,
                media_path=storage_path,
            )
        ],
    )
    await db_session.commit()
    return media[0]


async def test_media_link_works_until_it_expires(app, auth_client, db_session, settings):
    media = await _arrange_stored_image(db_session, settings)

    response = await auth_client.get(f"/v1/media/{media.id}")

    assert response.status_code == 200
    link = response.json()
    assert link["id"] == str(media.id)
    assert link["mime_type"] == "image/jpeg"
    url = link["url"]
    assert url.startswith(f"/v1/media/{media.id}/content?")
    # The file needs no service key, only the signed link.
    file = await auth_client.get(url, headers={"Authorization": "", "X-Business-Id": ""})
    assert file.status_code == 200
    assert file.content == b"\xff\xd8\xff\xe0"
    assert file.headers["content-type"] == "image/jpeg"

    links: MediaLinks = app.state.media_links
    links.clock = lambda: time.time() + settings.media_url_ttl_seconds + 1
    assert (await auth_client.get(url)).status_code == 403


async def test_media_link_cannot_be_altered_or_reused_for_another_file(
    auth_client, db_session, settings
):
    mine = await _arrange_stored_image(db_session, settings)
    theirs = await _arrange_stored_image(db_session, settings, business_id="rival", name="b.jpg")
    url = (await auth_client.get(f"/v1/media/{mine.id}")).json()["url"]
    query = parse_qs(urlsplit(url).query)

    # Another business's media can't be linked with this business's key...
    assert (await auth_client.get(f"/v1/media/{theirs.id}")).status_code == 404
    # ...and a link for one file doesn't open another, or a later expiry.
    other_file = f"/v1/media/{theirs.id}/content?{urlsplit(url).query}"
    assert (await auth_client.get(other_file)).status_code == 403
    expires, signature = int(query["expires"][0]), query["signature"][0]
    longer = f"/v1/media/{mine.id}/content?expires={expires + 3600}&signature={signature}"
    assert (await auth_client.get(longer)).status_code == 403
    forged = f"/v1/media/{mine.id}/content?expires={expires}&signature={'0' * 64}"
    assert (await auth_client.get(forged)).status_code == 403


async def test_media_not_downloaded_yet_is_409(auth_client, db_session):
    _, _, media = await add_conversation(
        db_session,
        messages=[Msg(0, type=StoredMessageType.IMAGE, media_status=MediaStatus.PENDING)],
    )
    await db_session.commit()
    assert (await auth_client.get(f"/v1/media/{media[0].id}")).status_code == 409


async def test_endpoints_are_documented_by_tag(api_client):
    schema = (await api_client.get("/openapi.json")).json()
    tags = {path: {op["tags"][0] for op in ops.values()} for path, ops in schema["paths"].items()}
    assert tags["/v1/conversations"] == {"conversations"}
    assert tags["/v1/conversations/{conversation_id}"] == {"conversations"}
    assert tags["/v1/conversations/{conversation_id}/messages"] == {"conversations"}
    assert tags["/v1/media/{media_id}"] == {"media"}
    assert tags["/v1/media/{media_id}/content"] == {"media"}
    assert "ServiceKey" in schema["components"]["securitySchemes"]
