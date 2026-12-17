"""Unit tests for the WhatsApp webhook endpoint and its routing (WIZ-4).

Purpose:
    Covers GET /webhooks/whatsapp (Meta's verify handshake) and POST (signed deliveries), using
    the JSON payloads in tests/fixtures and a processor that records what it is given.

How it is used:
    Run with `make test`. `webhook_client` is an app with test secrets, one known
    phone_number_id and the `processor` fixture (a RecordingProcessor) in place of MessageStore.

Contents:
    Handshake: the challenge is echoed only for the right mode and token; otherwise 403.
    Signatures: a missing or wrong signature, another secret, or a signature over re-serialised
    JSON gets 401 and nothing is processed; with no app secret every delivery is rejected.
    Routing: messages and statuses reach the processor with their business and contact,
    across entries and changes; unknown numbers, other objects and other fields are ignored.
    Robustness: the 200 is sent before processing, one failing item doesn't stop the rest,
    and malformed payloads get 200 and a log line. A 405 lists GET and POST in Allow.
    Helpers: fixture(name), sign(body), post(client, payload) and RecordingProcessor.
"""

import copy
import hashlib
import hmac
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.whatsapp_webhook import (
    Business,
    SettingsBusinessResolver,
    route_payload,
    signature_is_valid,
)
from tests.conftest import make_settings

FIXTURES = Path(__file__).parent / "fixtures"
APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"
PHONE_NUMBER_ID = "100000000000001"
URL = "/webhooks/whatsapp"


def fixture(name: str) -> dict:
    """Load tests/fixtures/<name>.json."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    """The X-Hub-Signature-256 value Meta would send for `body`."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class RecordingProcessor:
    """WebhookProcessor that keeps every item it is given, for assertions."""

    def __init__(self):
        self.messages = []
        self.statuses = []
        self.echoes = []

    async def process_message(self, item):
        """Record the message."""
        self.messages.append(item)

    async def process_status(self, item):
        """Record the status."""
        self.statuses.append(item)

    async def process_echo(self, item):
        """Record the echo (WIZ-77)."""
        self.echoes.append(item)


@pytest.fixture
def processor():
    """A fresh RecordingProcessor."""
    return RecordingProcessor()


@pytest.fixture
def webhook_client(processor):
    """A TestClient for an app with test secrets, one known number and `processor`."""
    settings = make_settings(
        whatsapp_app_secret=APP_SECRET,
        whatsapp_webhook_verify_token=VERIFY_TOKEN,
        whatsapp_phone_number_id=PHONE_NUMBER_ID,
        whatsapp_business_id="biz-1",
    )
    with TestClient(create_app(settings, webhook_processor=processor)) as client:
        yield client


def post(client, payload, *, signature=None, raw: bytes | None = None):
    """POST `payload` (or `raw` bytes) to the webhook, signed unless `signature` says otherwise."""
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    signature = sign(body) if signature is None else signature
    if signature:
        headers["X-Hub-Signature-256"] = signature
    return client.post(URL, content=body, headers=headers)


# --- GET verification handshake ---


def test_verify_returns_challenge_as_plain_text(webhook_client):
    response = webhook_client.get(
        URL,
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "1158201444",
        },
    )
    assert response.status_code == 200
    assert response.text == "1158201444"
    assert response.headers["content-type"].startswith("text/plain")


@pytest.mark.parametrize(
    "params",
    [
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN},
        {},
    ],
)
def test_verify_rejects_bad_requests_with_403(webhook_client, params):
    assert webhook_client.get(URL, params=params).status_code == 403


def test_verify_rejects_everything_when_no_token_is_configured():
    with TestClient(create_app(make_settings(whatsapp_webhook_verify_token=""))) as client:
        params = {"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"}
        assert client.get(URL, params=params).status_code == 403


# --- POST signature check ---


def test_missing_signature_returns_401_and_processes_nothing(webhook_client, processor):
    assert post(webhook_client, fixture("text_message"), signature="").status_code == 401
    assert processor.messages == []


@pytest.mark.parametrize(
    "signature",
    ["sha256=" + "0" * 64, "sha1=abc", "not-a-signature", sign(b"different body")],
)
def test_wrong_signature_returns_401_and_processes_nothing(webhook_client, processor, signature):
    assert post(webhook_client, fixture("text_message"), signature=signature).status_code == 401
    assert processor.messages == []


def test_signature_from_another_secret_is_rejected(webhook_client, processor):
    body = json.dumps(fixture("text_message")).encode()
    response = post(webhook_client, None, raw=body, signature=sign(body, "other-secret"))
    assert response.status_code == 401
    assert processor.messages == []


def test_signature_is_checked_against_the_raw_body(webhook_client, processor):
    # Same JSON, different bytes: a signature over re-serialised JSON must not pass.
    payload = fixture("text_message")
    pretty = json.dumps(payload, indent=2).encode()
    compact = json.dumps(payload).encode()
    response = post(webhook_client, None, raw=pretty, signature=sign(compact))
    assert response.status_code == 401
    assert post(webhook_client, None, raw=pretty, signature=sign(pretty)).status_code == 200


def test_all_deliveries_are_rejected_when_app_secret_is_not_set(processor):
    settings = make_settings(whatsapp_app_secret="", whatsapp_phone_number_id=PHONE_NUMBER_ID)
    with TestClient(create_app(settings, webhook_processor=processor)) as client:
        body = json.dumps(fixture("text_message")).encode()
        assert post(client, None, raw=body, signature=sign(body, "")).status_code == 401
    assert processor.messages == []


def test_signature_helper_accepts_uppercase_hex():
    body = b"{}"
    assert signature_is_valid(APP_SECRET, body, sign(body).upper().replace("SHA256=", "sha256="))


# --- POST routing to background processing ---


def test_text_message_is_queued_with_business_and_contact(webhook_client, processor):
    response = post(webhook_client, fixture("text_message"))
    assert response.status_code == 200
    assert len(processor.messages) == 1
    item = processor.messages[0]
    assert item.business == Business(id="biz-1")
    assert item.metadata.phone_number_id == PHONE_NUMBER_ID
    assert item.message.type == "text"
    assert item.message.text.body == "Hi, are you open on Sunday?"
    assert item.message.from_ == "447700900123"
    assert item.contact.profile.name == "Priya Customer"
    assert processor.statuses == []


def test_each_status_is_queued(webhook_client, processor):
    assert post(webhook_client, fixture("statuses")).status_code == 200
    assert [s.status.status for s in processor.statuses] == ["delivered", "failed"]
    assert processor.statuses[1].status.errors[0].code == 131047
    assert processor.messages == []


def test_media_message_keeps_type_specific_fields(webhook_client, processor):
    assert post(webhook_client, fixture("image_message")).status_code == 200
    message = processor.messages[0].message
    assert message.type == "image"
    assert message.body_for_type()["mime_type"] == "image/jpeg"
    assert message.context.id == "wamid.earlier"


def test_multiple_entries_and_changes_are_all_routed(webhook_client, processor):
    payload = fixture("text_message")
    payload["entry"].append(copy.deepcopy(fixture("statuses")["entry"][0]))
    payload["entry"][0]["changes"].append(copy.deepcopy(payload["entry"][0]["changes"][0]))
    assert post(webhook_client, payload).status_code == 200
    assert len(processor.messages) == 2
    assert len(processor.statuses) == 2


def test_200_is_sent_before_processing_starts():
    """Drive the ASGI app directly and record the order of events: the response must be
    fully sent before the processor runs, so slow processing never delays Meta's 200."""
    import asyncio

    events: list[str] = []

    class OrderProcessor(RecordingProcessor):
        async def process_message(self, item):
            events.append("processed")

    settings = make_settings(
        whatsapp_app_secret=APP_SECRET, whatsapp_phone_number_id=PHONE_NUMBER_ID
    )
    app = create_app(settings, webhook_processor=OrderProcessor())
    app.state.engine = None  # lifespan isn't needed for this route
    body = json.dumps(fixture("text_message")).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": URL,
        "raw_path": URL.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hub-signature-256", sign(body).encode()),
        ],
        "client": ("test", 1),
        "server": ("test", 80),
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            events.append(f"start {message['status']}")
        elif message["type"] == "http.response.body" and not message.get("more_body"):
            events.append("body sent")

    asyncio.run(app(scope, receive, send))
    assert events == ["start 200", "body sent", "processed"]


def test_one_failing_item_does_not_stop_the_rest(webhook_client, processor, caplog):
    calls = []

    async def flaky(item):
        calls.append(item.status.status)
        if item.status.status == "delivered":
            raise RuntimeError("boom")

    processor.process_status = flaky
    with caplog.at_level(logging.ERROR):
        assert post(webhook_client, fixture("statuses")).status_code == 200
    assert calls == ["delivered", "failed"]
    assert "failed to process whatsapp status" in caplog.text


# --- Unknown numbers and malformed payloads ---


def test_unknown_phone_number_id_is_logged_and_ignored(webhook_client, processor, caplog):
    payload = fixture("text_message")
    payload["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999"
    with caplog.at_level(logging.WARNING):
        response = post(webhook_client, payload)
    assert response.status_code == 200
    assert processor.messages == []
    assert "unknown phone_number_id" in caplog.text


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"\xff\xfe\x00",
        b"[]",
        b'{"object": "whatsapp_business_account", "entry": [{"changes": "nope"}]}',
        b'{"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": '
        b'[{"field": "messages", "value": {"messages": []}}]}]}',
    ],
)
def test_malformed_payload_is_logged_and_returns_200(webhook_client, processor, caplog, raw):
    with caplog.at_level(logging.WARNING):
        response = post(webhook_client, None, raw=raw)
    assert response.status_code == 200
    assert processor.messages == [] and processor.statuses == []
    assert "malformed" in caplog.text
    # The service is still healthy afterwards.
    assert webhook_client.get("/health").status_code == 200


def test_other_objects_and_fields_are_ignored(webhook_client, processor):
    other_object = fixture("text_message") | {"object": "page"}
    assert post(webhook_client, other_object).status_code == 200
    other_field = fixture("text_message")
    other_field["entry"][0]["changes"][0]["field"] = "account_update"
    assert post(webhook_client, other_field).status_code == 200
    assert processor.messages == []


# --- Routing unit tests ---


async def _route(payload, numbers):
    return await route_payload(
        WebhookPayload.model_validate(payload), SettingsBusinessResolver(numbers)
    )


def test_routing_splits_by_business():
    import asyncio

    payload = fixture("text_message")
    second = copy.deepcopy(payload["entry"][0])
    second["changes"][0]["value"]["metadata"]["phone_number_id"] = "100000000000002"
    payload["entry"].append(second)
    numbers = {PHONE_NUMBER_ID: Business("a"), "100000000000002": Business("b")}
    routed = asyncio.run(_route(payload, numbers))
    assert [m.business.id for m in routed.messages] == ["a", "b"]


def test_resolver_from_settings_without_a_number_resolves_nothing():
    import asyncio

    resolver = SettingsBusinessResolver.from_settings(make_settings(whatsapp_phone_number_id=""))
    assert asyncio.run(resolver.resolve(PHONE_NUMBER_ID)) is None


def test_405_lists_every_method_the_webhook_path_supports(webhook_client):
    response = webhook_client.put(URL)
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, POST"
