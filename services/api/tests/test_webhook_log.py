"""Unit tests for the webhook call log (WIZ-24), on SQLite migrated with the real migrations.

Purpose:
    Every call to /webhooks/whatsapp, accepted or not, ends up in webhook_events with the right
    signature result, response code, type, numbers and exact body, and logging never changes
    what Meta gets back. Postgres runs the main paths over HTTP in tests/api/test_webhook_log.py.

How it is used:
    Run with `make test`. `log_client` is an app with the log on, test secrets, one known
    number and a RecordingProcessor; rows() reads the table back.

Contents:
    POSTs: a signed text message and a signed status are stored and marked processed; missing,
    wrong and unconfigured signatures are stored as rejected with 401; invalid JSON, unknown
    numbers and other fields are stored as ignored with 200. Processor failures are stored as
    failed. GETs: verification calls are stored, with the verify token redacted.
    Safety: the response is the same with the log on or off; a failing log write changes
    nothing and processing still runs; nothing from the headers or secrets is stored.
    Bodies: long bodies are cut and flagged. extract() copes with any JSON.
    Retention: purge() deletes rows past the retention period; 0 days keeps everything.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import create_app
from app.models import ProcessingResult, SignatureResult, WebhookEvent, WebhookEventType
from app.services.webhook_log import WebhookCall, WebhookLog, extract
from tests.conftest import make_settings
from tests.support.whatsapp import TEST_APP_SECRET, encode, load_payload, signed_webhook

PHONE_NUMBER_ID = "106540352242922"
VERIFY_TOKEN = "test-verify-token"
URL = "/webhooks/whatsapp"


class RecordingProcessor:
    """Keeps every item; raises for messages when `fail` is set."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.messages = []
        self.statuses = []
        self.echoes = []

    async def process_message(self, item):
        """Record the message, or raise."""
        if self.fail:
            raise RuntimeError("database is down")
        self.messages.append(item)

    async def process_status(self, item):
        """Record the status."""
        self.statuses.append(item)

    async def process_echo(self, item):
        """Record the echo (WIZ-77)."""
        self.echoes.append(item)


@pytest.fixture
def database_url(tmp_path):
    """A fresh SQLite file migrated to head."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'log.db'}"
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


def log_settings(database_url, **overrides):
    """Settings with the webhook log on and the test secrets."""
    base = dict(
        database_url=database_url,
        webhook_log_enabled=True,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_webhook_verify_token=VERIFY_TOKEN,
        whatsapp_phone_number_id=PHONE_NUMBER_ID,
        whatsapp_business_id="biz-1",
    )
    base.update(overrides)
    return make_settings(**base)


@pytest.fixture
def processor():
    """A fresh RecordingProcessor."""
    return RecordingProcessor()


@pytest.fixture
def log_client(database_url, processor):
    """A TestClient for an app with the webhook log on."""
    app = create_app(log_settings(database_url), webhook_processor=processor)
    with TestClient(app) as client:
        yield client


async def rows(database_url) -> list[WebhookEvent]:
    """Every webhook_events row, oldest first."""
    engine = create_async_engine(database_url)
    try:
        async with async_sessionmaker(engine)() as session:
            result = await session.scalars(select(WebhookEvent).order_by(WebhookEvent.received_at))
            return list(result)
    finally:
        await engine.dispose()


def text_payload():
    """A text message to the known number."""
    return load_payload("text_message", phone_number_id=PHONE_NUMBER_ID, text="Do you deliver?")


def status_payload():
    """A delivered status for the known number."""
    return load_payload("status_update", phone_number_id=PHONE_NUMBER_ID)


# --- POST ---


async def test_signed_text_message_is_logged_as_processed(log_client, database_url, processor):
    payload = text_payload()
    kwargs = signed_webhook(payload)
    response = log_client.post(URL, **kwargs)

    assert response.status_code == 200
    assert len(processor.messages) == 1
    [row] = await rows(database_url)
    assert row.method == "POST"
    assert row.signature_result is SignatureResult.VALID
    assert row.response_code == 200
    assert row.event_type is WebhookEventType.MESSAGE
    assert row.processing_result is ProcessingResult.PROCESSED
    assert row.processing_error is None
    assert row.business_id == "biz-1"
    assert row.phone_number_id == PHONE_NUMBER_ID
    assert row.contact_number == "447700900123"
    assert row.wamid == payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"]
    assert row.raw_body == kwargs["content"].decode()
    assert row.body == payload
    assert row.body_bytes == len(kwargs["content"])
    assert row.body_truncated is False
    assert row.received_at is not None


async def test_signed_status_is_logged(log_client, database_url, processor):
    log_client.post(URL, **signed_webhook(status_payload()))

    [row] = await rows(database_url)
    assert row.event_type is WebhookEventType.STATUS
    assert row.signature_result is SignatureResult.VALID
    assert row.contact_number == "447700900123"
    assert row.wamid.startswith("wamid.")
    assert row.processing_result is ProcessingResult.PROCESSED
    assert len(processor.statuses) == 1


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, SignatureResult.MISSING),
        ("sha256=" + "0" * 64, SignatureResult.INVALID),
        ("not-a-signature", SignatureResult.INVALID),
    ],
)
async def test_unsigned_or_badly_signed_post_is_logged_as_rejected(
    log_client, database_url, processor, header, expected
):
    body = encode(status_payload())
    headers = {"Content-Type": "application/json"}
    if header:
        headers["X-Hub-Signature-256"] = header
    response = log_client.post(URL, content=body, headers=headers)

    assert response.status_code == 401
    assert processor.statuses == []
    [row] = await rows(database_url)
    assert row.signature_result is expected
    assert row.response_code == 401
    assert row.processing_result is ProcessingResult.REJECTED
    assert row.event_type is WebhookEventType.STATUS
    assert row.raw_body == body.decode()


async def test_post_without_app_secret_is_logged_as_not_configured(database_url):
    app = create_app(log_settings(database_url, whatsapp_app_secret=""))
    with TestClient(app) as client:
        response = client.post(URL, **signed_webhook(text_payload()))

    assert response.status_code == 401
    [row] = await rows(database_url)
    assert row.signature_result is SignatureResult.NOT_CONFIGURED


@pytest.mark.parametrize("raw", [b"{not json", b"", b"\xff\xfe", b'{"object": 1}'])
async def test_malformed_body_is_logged_as_ignored(log_client, database_url, raw):
    response = log_client.post(URL, **signed_webhook(raw))

    assert response.status_code == 200
    [row] = await rows(database_url)
    assert row.signature_result is SignatureResult.VALID
    assert row.processing_result is ProcessingResult.IGNORED
    assert row.processing_error.startswith("malformed payload")
    assert row.event_type is WebhookEventType.OTHER
    assert row.body_bytes == len(raw)
    if raw == b"{not json":
        assert row.body is None
        assert row.raw_body == "{not json"


async def test_unknown_number_is_logged_as_ignored(log_client, database_url, processor):
    payload = load_payload("text_message", phone_number_id="999")
    log_client.post(URL, **signed_webhook(payload))

    [row] = await rows(database_url)
    assert row.processing_result is ProcessingResult.IGNORED
    assert row.processing_error == "unknown phone_number_id"
    assert row.event_type is WebhookEventType.MESSAGE
    assert row.phone_number_id == "999"
    assert row.business_id is None
    assert processor.messages == []


async def test_other_field_is_logged_as_ignored(log_client, database_url):
    payload = status_payload()
    payload["entry"][0]["changes"][0]["field"] = "account_update"
    log_client.post(URL, **signed_webhook(payload))

    [row] = await rows(database_url)
    assert row.processing_result is ProcessingResult.IGNORED
    assert row.processing_error == "ignored field account_update"


async def test_processing_failure_is_logged(database_url):
    app = create_app(log_settings(database_url), webhook_processor=RecordingProcessor(fail=True))
    with TestClient(app) as client:
        response = client.post(URL, **signed_webhook(text_payload()))

    assert response.status_code == 200
    [row] = await rows(database_url)
    assert row.processing_result is ProcessingResult.FAILED
    assert "RuntimeError: database is down" in row.processing_error


# --- GET ---


async def test_verification_call_is_logged_without_the_token(log_client, database_url):
    params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "42"}
    response = log_client.get(URL, params=params)

    assert response.text == "42"
    [row] = await rows(database_url)
    assert row.method == "GET"
    assert row.event_type is WebhookEventType.VERIFICATION
    assert row.signature_result is SignatureResult.NOT_APPLICABLE
    assert row.response_code == 200
    assert row.processing_result is ProcessingResult.PROCESSED
    assert row.query_params == {
        "hub.mode": "subscribe",
        "hub.verify_token": "[redacted]",
        "hub.challenge": "42",
    }
    assert row.raw_body is None


async def test_rejected_verification_is_logged(log_client, database_url):
    params = {"hub.mode": "subscribe", "hub.verify_token": "guess", "hub.challenge": "42"}
    response = log_client.get(URL, params=params)

    assert response.status_code == 403
    [row] = await rows(database_url)
    assert row.response_code == 403
    assert row.processing_result is ProcessingResult.REJECTED
    assert row.processing_error == "verify token did not match"
    assert "guess" not in json.dumps(row.query_params)


# --- Safety ---


@pytest.mark.parametrize("enabled", [True, False])
def test_response_is_the_same_with_the_log_on_or_off(database_url, enabled):
    app = create_app(log_settings(database_url, webhook_log_enabled=enabled))
    with TestClient(app) as client:
        ok = client.post(URL, **signed_webhook(text_payload()))
        bad = client.post(URL, content=b"{}", headers={"Content-Type": "application/json"})
        get = client.get(URL, params={"hub.mode": "subscribe", "hub.verify_token": "x"})
    assert (ok.status_code, ok.content) == (200, b"")
    assert (bad.status_code, bad.content) == (401, b"")
    assert (get.status_code, get.text) == (403, "Forbidden")


async def test_failed_log_write_changes_nothing_and_processing_still_runs(tmp_path, processor):
    # No migrations, so the insert fails.
    url = f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}"
    app = create_app(log_settings(url), webhook_processor=processor)
    with TestClient(app) as client:
        response = client.post(URL, **signed_webhook(text_payload()))
    assert response.status_code == 200
    assert len(processor.messages) == 1


async def test_disabled_log_stores_nothing(database_url, processor):
    app = create_app(
        log_settings(database_url, webhook_log_enabled=False), webhook_processor=processor
    )
    with TestClient(app) as client:
        client.post(URL, **signed_webhook(text_payload()))
    assert await rows(database_url) == []
    assert len(processor.messages) == 1


async def test_no_secret_or_header_is_stored(log_client, database_url):
    kwargs = signed_webhook(text_payload())
    log_client.post(URL, **kwargs)
    log_client.get(URL, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN})

    stored = json.dumps(
        [
            {c.name: str(getattr(r, c.name)) for c in WebhookEvent.__table__.columns}
            for r in await rows(database_url)
        ]
    )
    assert TEST_APP_SECRET not in stored
    assert VERIFY_TOKEN not in stored
    assert kwargs["headers"]["X-Hub-Signature-256"] not in stored


# --- Bodies and extraction ---


def test_long_bodies_are_cut_and_flagged():
    log = WebhookLog(None, max_body_bytes=10)
    row = log.build(
        WebhookCall(
            method="POST",
            response_code=200,
            signature=SignatureResult.VALID,
            result=ProcessingResult.IGNORED,
            body=b'{"object": "whatsapp_business_account"}',
        )
    )
    assert row.raw_body == '{"object":'
    assert row.body is None
    assert row.body_truncated is True
    assert row.body_bytes == 39


@pytest.mark.parametrize(
    "data",
    [None, [], "text", {"entry": "x"}, {"entry": [{"changes": [{"value": []}]}]}, {"entry": [1]}],
)
def test_extract_copes_with_any_json(data):
    found = extract(data)
    assert found.event_type is WebhookEventType.OTHER
    assert found.wamid is None


# --- Retention ---


async def test_purge_deletes_rows_past_retention(database_url):
    engine = create_async_engine(database_url)
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    log = WebhookLog(sessionmaker, retention_days=30)
    now = datetime.now(UTC)
    for days in (31, 29, 0):
        await log.insert(
            WebhookCall(
                method="GET",
                response_code=200,
                signature=SignatureResult.NOT_APPLICABLE,
                result=ProcessingResult.PROCESSED,
                received_at=now - timedelta(days=days),
            )
        )

    assert await log.purge(now) == 1
    assert len(await rows(database_url)) == 2
    assert await WebhookLog(sessionmaker, retention_days=0).purge(now + timedelta(days=999)) == 0
    assert len(await rows(database_url)) == 2
    await engine.dispose()
