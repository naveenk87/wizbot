"""Unit tests for the conversations read API (WIZ-11) on SQLite: cursors, signed media links,
S3 presigning, and the list and messages routes end to end on a migrated SQLite file.

The Postgres API tests in tests/api/test_conversations.py cover the acceptance criteria in
depth; these keep the same code paths working on the SQLite used by the unit tests.

How it is used:
    Run with `make test` (part of the default pytest run).

Contents:
    test_*: one test per behaviour.
"""

import uuid
from datetime import UTC, datetime

import httpx
import pytest

from app.main import create_app
from app.models import Media, MediaStatus, StoredMessageType
from app.services.conversations import InvalidCursor, decode_cursor, encode_cursor
from app.services.media import LocalMediaStorage, S3MediaStorage
from app.services.media_links import MediaLinks, MediaUnavailable
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.conversations import Msg, add_conversation


def _media(**overrides) -> Media:
    values = dict(
        id=uuid.uuid4(),
        business_id="shop",
        message_id=uuid.uuid4(),
        wa_media_id="m1",
        status=MediaStatus.STORED,
        storage_backend="local",
        storage_path="shop/2026/11/a.jpg",
    )
    values.update(overrides)
    return Media(**values)


def test_cursor_round_trips():
    at = datetime(2026, 11, 1, 9, 0, 0, 123456, tzinfo=UTC)
    row_id = uuid.uuid4()
    assert decode_cursor("conversations", encode_cursor("conversations", at, row_id)) == (
        at,
        row_id,
    )


@pytest.mark.parametrize(
    "cursor", ["", "!!!", "bm9wZQ", encode_cursor("other", datetime.now(UTC), uuid.uuid4())]
)
def test_bad_cursors_are_refused(cursor):
    with pytest.raises(InvalidCursor):
        decode_cursor("conversations", cursor)


async def test_local_media_link_is_signed_and_expires(tmp_path):
    now = [1_800_000_000.0]
    links = MediaLinks(
        LocalMediaStorage(tmp_path), secret="s", ttl_seconds=60, clock=lambda: now[0]
    )
    media = _media()
    url, expires_at = await links.link_for(media)
    query = dict(part.split("=") for part in url.split("?")[1].split("&"))
    expires = int(query["expires"])
    assert expires_at == datetime.fromtimestamp(1_800_000_060, UTC)
    assert links.verify(media, expires, query["signature"])
    assert not links.verify(_media(id=uuid.uuid4()), expires, query["signature"])
    assert not links.verify(_media(id=media.id, business_id="rival"), expires, query["signature"])
    now[0] += 61
    assert not links.verify(media, expires, query["signature"])


@pytest.mark.parametrize(
    "media",
    [
        _media(status=MediaStatus.PENDING, storage_path=None, storage_backend=None),
        _media(status=MediaStatus.FAILED, storage_path=None, storage_backend=None),
        _media(storage_backend="s3", storage_path="s3://bucket/a.jpg"),
    ],
    ids=["pending", "failed", "other-backend"],
)
async def test_unlinkable_media(tmp_path, media):
    links = MediaLinks(LocalMediaStorage(tmp_path), secret="s", ttl_seconds=60)
    with pytest.raises(MediaUnavailable):
        await links.link_for(media)


def test_local_path_stays_inside_the_storage_folder(tmp_path):
    links = MediaLinks(LocalMediaStorage(tmp_path), secret="s", ttl_seconds=60)
    with pytest.raises(MediaUnavailable):
        links.local_path(_media(storage_path="../../etc/passwd"))


async def test_s3_media_link_is_presigned():
    class FakeS3:
        def generate_presigned_url(self, operation, Params, ExpiresIn):  # noqa: N803
            self.call = (operation, Params, ExpiresIn)
            return "https://bucket.s3.example/a.jpg?X-Amz-Signature=x"

    client = FakeS3()
    links = MediaLinks(S3MediaStorage(client, "bucket", "p/"), secret="s", ttl_seconds=60)
    media = _media(storage_backend="s3", storage_path="s3://bucket/p/a.jpg", filename="a b.jpg")
    url, _ = await links.link_for(media)
    assert url.startswith("https://bucket.s3.example/")
    operation, params, expires_in = client.call
    assert (operation, params["Bucket"], params["Key"], expires_in) == (
        "get_object",
        "bucket",
        "p/a.jpg",
        60,
    )
    assert params["ResponseContentDisposition"] == "inline; filename*=UTF-8''a%20b.jpg"


async def test_routes_work_on_sqlite(database_url, sessionmaker, tmp_path):
    async with sessionmaker() as session:
        first, _, _ = await add_conversation(session, wa_id="447700900001", messages=[Msg(0)])
        second, messages, media = await add_conversation(
            session,
            wa_id="447700900002",
            name="Bea",
            messages=[
                Msg(1),
                Msg(
                    2,
                    type=StoredMessageType.IMAGE,
                    media_status=MediaStatus.STORED,
                    media_path="shop/x.jpg",
                ),
            ],
        )
        await session.commit()
    (tmp_path / "media" / "shop").mkdir(parents=True)
    (tmp_path / "media" / "shop" / "x.jpg").write_bytes(b"img")
    app = create_app(
        make_settings(database_url=database_url, media_local_dir=str(tmp_path / "media"))
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            page1 = (await client.get("/v1/conversations", params={"limit": 1})).json()
            assert [i["id"] for i in page1["items"]] == [str(second.id)]
            assert page1["items"][0]["last_message"]["type"] == "image"
            page2 = (
                await client.get(
                    "/v1/conversations", params={"limit": 1, "cursor": page1["next_cursor"]}
                )
            ).json()
            assert [i["id"] for i in page2["items"]] == [str(first.id)]
            assert page2["next_cursor"] is None
            found = (await client.get("/v1/conversations", params={"q": "bea"})).json()
            assert [i["id"] for i in found["items"]] == [str(second.id)]

            newest = (
                await client.get(
                    f"/v1/conversations/{second.id}/messages", params={"order": "desc", "limit": 1}
                )
            ).json()
            assert [i["id"] for i in newest["items"]] == [str(messages[1].id)]
            older = (
                await client.get(
                    f"/v1/conversations/{second.id}/messages",
                    params={"order": "desc", "cursor": newest["next_cursor"]},
                )
            ).json()
            assert [i["id"] for i in older["items"]] == [str(messages[0].id)]

            link = (await client.get(f"/v1/media/{media[0].id}")).json()
            assert (await client.get(link["url"])).content == b"img"
