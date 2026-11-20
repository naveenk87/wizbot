"""Downloading and storing inbound media (WIZ-10), with the Graph API mocked.

Purpose:
    Unit tests for app.services.media and the media path of MessageStore, on SQLite with the
    real migrations, writing files to a temporary folder.

How it is used:
    Run with `make test`. make_store() builds a MessageStore with a MediaDownloader on the
    FakeGraph from tests/support/graph.py; deliver() routes and processes a payload.

Contents:
    Images, documents, audio, video and stickers are stored and linked to their message; text
    has no media. Transient failures are retried, persistent ones recorded with the message
    kept; 4xx, a missing token, a bad hash and oversize files are handled. Storage failures are
    retried, repeats don't download again, a failed row can be fetched later, local storage
    stays in its folder, S3 storage puts the object, settings pick the backend, and the app
    downloads media by default.
"""

import hashlib
import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Media, MediaStatus, Message, StoredMessageType
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.media import (
    GraphMediaClient,
    LocalMediaStorage,
    MediaDownloader,
    S3MediaStorage,
    SettingsAccessTokenProvider,
    storage_from_settings,
)
from app.services.message_store import MessageStore
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.graph import API_VERSION, GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.sqlite import rows
from tests.support.whatsapp import change_value, load_payload, signed_webhook

SHOP_NUMBER = "1000000000000010"
RESOLVER = SettingsBusinessResolver(numbers={SHOP_NUMBER: Business(id="shop")})
IMAGE_ID = "1234567890123456"  # the media ID in the image_message fixture
JPEG = b"\xff\xd8\xff\xe0" + b"fake jpeg" * 100
LOOKUP_HOST = "graph.test"
DOWNLOAD_HOST = "lookaside.test"


@pytest.fixture
def graph():
    graph = FakeGraph()
    graph.add_media(IMAGE_ID, JPEG, mime_type="image/jpeg")
    return graph


@pytest.fixture
def media_dir(tmp_path):
    return tmp_path / "media"


@pytest.fixture
async def make_store(sessionmaker, graph, media_dir):
    clients = []

    def make(*, token=TOKEN, attempts=3, max_bytes=10_000_000, storage=None):
        http = graph.http_client()
        clients.append(http)
        downloader = MediaDownloader(
            sessionmaker,
            graph=GraphMediaClient(
                http, base_url=GRAPH_BASE_URL, api_version=API_VERSION, max_bytes=max_bytes
            ),
            storage=storage or LocalMediaStorage(media_dir),
            tokens=SettingsAccessTokenProvider(token),
            attempts=attempts,
            backoff_seconds=0,
        )
        return MessageStore(sessionmaker, media=downloader)

    yield make
    for http in clients:
        await http.aclose()


async def deliver(store, payload):
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    for item in routed.messages:
        await store.process_message(item)


def image_payload(**overrides):
    return load_payload("image_message", phone_number_id=SHOP_NUMBER, **overrides)


def document_payload(media_id="9876543210", filename="invoice-0042.pdf"):
    payload = image_payload(message_id="wamid.DOCUMENT1")
    [message] = change_value(payload)["messages"]
    del message["image"]
    message["type"] = "document"
    message["document"] = {
        "filename": filename,
        "mime_type": "application/pdf",
        "sha256": "ignored-webhook-hash",
        "id": media_id,
    }
    return payload


async def the_media(sessionmaker):
    [media] = await rows(sessionmaker, Media)
    return media


async def test_image_is_downloaded_stored_and_linked_to_its_message(
    make_store, sessionmaker, graph, media_dir
):
    await deliver(make_store(), image_payload())

    [message] = await rows(sessionmaker, Message)
    media = await the_media(sessionmaker)
    assert message.type == StoredMessageType.IMAGE
    assert (media.message_id, media.business_id) == (message.id, "shop")
    assert media.status == MediaStatus.STORED
    assert media.wa_media_id == IMAGE_ID
    assert media.mime_type == "image/jpeg"
    assert media.size_bytes == len(JPEG)
    assert media.sha256 == hashlib.sha256(JPEG).hexdigest()
    assert (media.attempts, media.last_error) == (1, None)
    assert media.downloaded_at is not None
    assert media.storage_backend == "local"
    assert media.storage_path.startswith("shop/") and media.storage_path.endswith(".jpg")
    assert (media_dir / media.storage_path).read_bytes() == JPEG
    # Both Graph calls carried the business's token.
    assert [r.url.host for r in graph.requests] == [LOOKUP_HOST, DOWNLOAD_HOST]
    assert graph.requests[0].url.path == f"/{API_VERSION}/{IMAGE_ID}"


async def test_document_keeps_its_filename_and_type(make_store, sessionmaker, graph, media_dir):
    pdf = b"%PDF-1.7 fake"
    graph.add_media("9876543210", pdf, mime_type="application/pdf")

    await deliver(make_store(), document_payload())

    media = await the_media(sessionmaker)
    assert media.status == MediaStatus.STORED
    assert (media.filename, media.mime_type) == ("invoice-0042.pdf", "application/pdf")
    assert media.storage_path.endswith(".pdf")
    assert (media_dir / media.storage_path).read_bytes() == pdf


@pytest.mark.parametrize("message_type", ["audio", "video", "sticker"])
async def test_other_media_types_are_downloaded(make_store, sessionmaker, graph, message_type):
    payload = image_payload()
    [message] = change_value(payload)["messages"]
    message["type"] = message_type
    message[message_type] = {"id": "5550001", "mime_type": "application/octet-stream"}
    del message["image"]
    graph.add_media("5550001", b"bytes", mime_type="audio/ogg")

    await deliver(make_store(), payload)

    media = await the_media(sessionmaker)
    assert (media.status, media.mime_type, media.size_bytes) == (MediaStatus.STORED, "audio/ogg", 5)


async def test_text_message_has_no_media(make_store, sessionmaker, graph):
    await deliver(make_store(), load_payload("text_message", phone_number_id=SHOP_NUMBER))

    assert await rows(sessionmaker, Media) == []
    assert graph.requests == []


@pytest.mark.parametrize(
    "failures",
    [
        {"lookup": [500]},
        {"lookup": [429, 503]},
        {"download": [502]},
        {"download": [httpx.ReadTimeout("timed out")]},
        {"lookup": [httpx.ConnectError("refused")], "download": [500]},
    ],
)
async def test_transient_failures_are_retried(make_store, sessionmaker, graph, failures):
    graph.fail_lookup(*failures.get("lookup", []))
    graph.fail_download(*failures.get("download", []))

    await deliver(make_store(attempts=3), image_payload())

    media = await the_media(sessionmaker)
    assert media.status == MediaStatus.STORED
    failed_attempts = len(failures.get("lookup", [])) + len(failures.get("download", []))
    assert media.attempts == failed_attempts + 1
    assert media.last_error is None


async def test_download_that_keeps_failing_is_recorded_and_the_message_kept(
    make_store, sessionmaker, graph, media_dir, caplog
):
    graph.fail_lookup(500, 500, 500, 500)

    with caplog.at_level(logging.ERROR, logger="app.services.media"):
        await deliver(make_store(attempts=3), image_payload())

    media = await the_media(sessionmaker)
    assert media.status == MediaStatus.FAILED
    assert media.attempts == 3
    assert media.last_error == "media lookup returned HTTP 500"
    assert media.storage_path is None
    assert graph.calls_to(LOOKUP_HOST) == 3  # limited: the fourth failure is never asked for
    [message] = await rows(sessionmaker, Message)
    assert message.text_body == "Is this item in stock?"
    assert not media_dir.exists() or not any(media_dir.rglob("*.jpg"))
    assert any("download failed" in r.message for r in caplog.records)


@pytest.mark.parametrize(("status", "error"), [(404, "HTTP 404"), (401, "HTTP 401")])
async def test_client_errors_are_not_retried(make_store, sessionmaker, graph, status, error):
    graph.fail_lookup(status)

    await deliver(make_store(attempts=3), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 1)
    assert error in media.last_error
    assert graph.calls_to(LOOKUP_HOST) == 1


async def test_wrong_token_fails_without_retrying(make_store, sessionmaker, graph):
    await deliver(make_store(token="expired-token"), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 1)
    assert "HTTP 401" in media.last_error


async def test_no_access_token_records_the_failure_without_calling_graph(
    make_store, sessionmaker, graph
):
    await deliver(make_store(token=""), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 0)
    assert "access token" in media.last_error
    assert graph.requests == []


async def test_corrupt_download_fails_its_hash_check_and_is_retried(
    make_store, sessionmaker, graph
):
    graph.reported_sha256[IMAGE_ID] = "0" * 64

    await deliver(make_store(attempts=2), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 2)
    assert "SHA-256" in media.last_error


async def test_media_over_the_size_limit_is_refused(make_store, sessionmaker, graph):
    await deliver(make_store(max_bytes=100), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.FAILED, 1)
    assert "limit" in media.last_error
    assert graph.calls_to(DOWNLOAD_HOST) == 0  # refused on the reported size


async def test_storage_failure_is_retried(make_store, sessionmaker, graph, media_dir):
    class FlakyStorage(LocalMediaStorage):
        calls = 0

        async def save(self, key, content, content_type):
            FlakyStorage.calls += 1
            if FlakyStorage.calls == 1:
                raise OSError("disk full")
            return await super().save(key, content, content_type)

    await deliver(make_store(storage=FlakyStorage(media_dir)), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.STORED, 2)


async def test_repeated_delivery_does_not_download_again(make_store, sessionmaker, graph):
    store = make_store()
    await deliver(store, image_payload())
    await deliver(store, image_payload())

    assert len(await rows(sessionmaker, Media)) == 1
    assert graph.calls_to(LOOKUP_HOST) == 1


async def test_without_a_downloader_media_rows_stay_pending(sessionmaker):
    await deliver(MessageStore(sessionmaker), image_payload())

    media = await the_media(sessionmaker)
    assert (media.status, media.attempts, media.mime_type) == (
        MediaStatus.PENDING,
        0,
        "image/jpeg",
    )


async def test_fetch_retries_a_failed_media_row_later(make_store, sessionmaker, graph):
    graph.fail_lookup(500)
    store = make_store(attempts=1)
    await deliver(store, image_payload())
    media = await the_media(sessionmaker)
    assert media.status == MediaStatus.FAILED

    assert await store.media.fetch(media) == MediaStatus.STORED
    media = await the_media(sessionmaker)
    assert (media.status, media.attempts) == (MediaStatus.STORED, 2)


async def test_local_storage_refuses_keys_outside_its_folder(tmp_path):
    storage = LocalMediaStorage(tmp_path / "media")
    with pytest.raises(ValueError, match="escapes"):
        await storage.save("../outside.jpg", b"x", "image/jpeg")
    assert not (tmp_path / "outside.jpg").exists()


class FakeS3:
    """The one boto3 S3 client call S3MediaStorage makes, kept in memory."""

    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, ContentType=None):  # noqa: N803
        self.objects[(Bucket, Key)] = (Body, ContentType)
        return {}


async def test_s3_storage_puts_the_object_and_returns_its_url(make_store, sessionmaker):
    s3 = FakeS3()

    await deliver(
        make_store(storage=S3MediaStorage(s3, "wizbot-media", "whatsapp-media/")), image_payload()
    )

    media = await the_media(sessionmaker)
    [(bucket, key)] = s3.objects
    assert bucket == "wizbot-media" and key.startswith("whatsapp-media/shop/")
    assert s3.objects[(bucket, key)] == (JPEG, "image/jpeg")
    assert media.storage_backend == "s3"
    assert media.storage_path == f"s3://wizbot-media/{key}"


def test_storage_backend_comes_from_settings(tmp_path, monkeypatch):
    local = storage_from_settings(make_settings(media_local_dir=str(tmp_path)))
    assert isinstance(local, LocalMediaStorage) and local.root == tmp_path.resolve()

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    s3 = storage_from_settings(
        make_settings(
            media_storage_backend="s3",
            media_s3_bucket="wizbot-media",
            media_s3_region="eu-west-2",
            media_s3_endpoint_url="http://localhost:9000",
        )
    )
    assert isinstance(s3, S3MediaStorage)
    assert (s3.bucket, s3.prefix) == ("wizbot-media", "whatsapp-media/")
    assert s3.client.meta.endpoint_url == "http://localhost:9000"

    with pytest.raises(ValueError, match="MEDIA_S3_BUCKET"):
        storage_from_settings(make_settings(media_storage_backend="s3"))
    with pytest.raises(ValueError):
        Settings(media_storage_backend="ftp")


async def test_webhook_downloads_media_by_default(
    database_url, sessionmaker, tmp_path, monkeypatch
):
    """The app wires the downloader up from settings: a signed image delivery ends up on disk."""
    graph = FakeGraph()
    graph.add_media(IMAGE_ID, JPEG)
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    settings = make_settings(
        database_url=database_url,
        whatsapp_app_secret="test-app-secret",
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
        whatsapp_access_token=TOKEN,
        whatsapp_graph_base_url=GRAPH_BASE_URL,
        media_local_dir=str(tmp_path / "media"),
    )

    with TestClient(create_app(settings)) as client:
        response = client.post("/webhooks/whatsapp", **signed_webhook(image_payload()))

    assert response.status_code == 200
    media = await the_media(sessionmaker)
    assert media.status == MediaStatus.STORED
    assert (Path(tmp_path / "media") / media.storage_path).read_bytes() == JPEG
