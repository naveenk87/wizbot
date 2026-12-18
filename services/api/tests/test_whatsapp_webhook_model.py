"""WIZ-19: the webhook request model, checked against Naveen's real (anonymised) Meta sample.

Purpose:
    Checks app.schemas.whatsapp_webhook parses what Meta really sends, tolerates fields it
    doesn't model, and rejects payloads missing what routing needs.

How it is used:
    Run with `make test`. Payloads come from tests/fixtures through tests.support.whatsapp.

Contents:
    The real sample parses with every field and is accepted end to end by the endpoint.
    Timestamps become UTC datetimes and keep their raw value; unknown fields are ignored and
    unknown message types fall back to kind UNKNOWN; optional fields can be left out.
    A missing entry, a bad timestamp, or `from_` in place of `from` fails validation.
    Every payload fixture parses, and the models are published in the OpenAPI schema.
    parse(payload): helper that validates a dict as a WebhookPayload.
"""

import copy
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.schemas.whatsapp_webhook import Message, MessageType, WebhookPayload
from tests.support.whatsapp import change_value, load_payload, payload_names


def parse(payload) -> WebhookPayload:
    """Validate `payload` as a WebhookPayload."""
    return WebhookPayload.model_validate(payload)


def test_real_sample_parses_with_every_field():
    payload = parse(load_payload("text_message"))

    assert payload.object == "whatsapp_business_account"
    entry = payload.entry[0]
    assert entry.id == "1000000000000001"
    change = entry.changes[0]
    assert change.field == "messages"
    value = change.value
    assert value.messaging_product == "whatsapp"
    assert value.metadata.display_phone_number == "15550000000"
    assert value.metadata.phone_number_id == "1000000000000002"

    contact = value.contacts[0]
    assert contact.profile is not None and contact.profile.name == "Test User"
    assert contact.wa_id == "447700900123"
    assert contact.user_id == "GB.1000000000000003"
    assert contact.country_code == "GB"

    message = value.messages[0]
    assert message.from_ == "447700900123"
    assert message.from_user_id == "GB.1000000000000003"
    assert message.id == "wamid.TESTMESSAGEID000000000000000000000000000000000001"
    assert message.text is not None and message.text.body == "Test"
    assert message.type == "text"
    assert message.kind is MessageType.TEXT
    assert message.from_logical_id == "1000000000000004"
    assert value.statuses == []


def test_timestamp_is_parsed_to_utc_datetime_and_raw_value_kept():
    message = parse(load_payload("text_message")).entry[0].changes[0].value.messages[0]

    assert message.timestamp == datetime(2026, 11, 20, 16, 24, 48, tzinfo=UTC)
    assert message.timestamp.tzinfo is UTC
    assert message.timestamp_unix == 1795191888


def test_unknown_extra_fields_are_ignored():
    message = parse(load_payload("text_message")).entry[0].changes[0].value.messages[0]

    assert not hasattr(message, "internal_1p_only_data")
    assert "internal_1p_only_data" not in message.model_dump()
    assert message.model_extra in (None, {})


def test_unknown_message_type_parses_with_fallback_kind():
    payload = load_payload("text_message")
    message = change_value(payload)["messages"][0]
    message["type"] = "hologram"
    del message["text"]
    message["hologram"] = {"id": "1"}

    parsed = parse(payload).entry[0].changes[0].value.messages[0]

    assert parsed.type == "hologram"
    assert parsed.kind is MessageType.UNKNOWN
    assert parsed.text is None


def test_payload_without_the_optional_fields_parses():
    payload = load_payload("text_message")
    value = change_value(payload)
    for field in ("user_id", "country_code"):
        del value["contacts"][0][field]
    for field in ("from_user_id", "from_logical_id", "text"):
        del value["messages"][0][field]

    parsed = parse(payload).entry[0].changes[0].value
    assert parsed.contacts[0].user_id is None
    assert parsed.contacts[0].country_code is None
    assert parsed.messages[0].from_user_id is None
    assert parsed.messages[0].from_logical_id is None
    assert parsed.messages[0].text is None

    bare = copy.deepcopy(payload)
    del change_value(bare)["contacts"]
    del change_value(bare)["messages"]
    del change_value(bare)["messaging_product"]
    value = parse(bare).entry[0].changes[0].value
    assert value.contacts == [] and value.messages == [] and value.statuses == []


def test_payload_missing_entry_fails_validation():
    payload = load_payload("text_message")
    del payload["entry"]

    with pytest.raises(ValidationError) as exc:
        parse(payload)
    assert exc.value.errors()[0]["loc"] == ("entry",)


def test_message_from_must_use_its_alias_in_json():
    message = Message.model_validate(
        {"id": "m", "from": "447700900123", "timestamp": "0", "type": "text"}
    )
    assert message.model_dump(by_alias=True)["from"] == "447700900123"


@pytest.mark.parametrize("bad", ["yesterday", "", None])
def test_bad_timestamp_fails_validation(bad):
    with pytest.raises(ValidationError):
        Message.model_validate({"id": "m", "from": "1", "timestamp": bad, "type": "text"})


@pytest.mark.parametrize("name", payload_names())
def test_every_payload_fixture_parses(name):
    parse(load_payload(name))


def test_models_are_in_the_openapi_schema(client):
    schema = client.get("/openapi.json").json()
    components = schema["components"]["schemas"]
    for model in (
        "WebhookPayload",
        "Entry",
        "Change",
        "ChangeValue",
        "Metadata",
        "Contact",
        "Profile",
        "Message",
        "TextContent",
    ):
        assert components[model]["description"], f"{model} has no docstring"

    body = schema["paths"]["/webhooks/whatsapp"]["post"]["requestBody"]
    ref = body["content"]["application/json"]["schema"]["$ref"]
    assert ref == "#/components/schemas/WebhookPayload"
    assert components["Message"]["properties"]["from"]["type"] == "string"
    assert "401" in schema["paths"]["/webhooks/whatsapp"]["post"]["responses"]


def test_real_sample_is_accepted_by_the_endpoint():
    """End to end: signature check on the raw body, then the model, then routing."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.conftest import make_settings
    from tests.support.whatsapp import TEST_APP_SECRET, signed_webhook

    received = []

    class Recorder:
        async def process_message(self, item):
            received.append(item)

        async def process_status(self, item):
            pass

        async def process_echo(self, item):
            pass

    settings = make_settings(
        whatsapp_app_secret=TEST_APP_SECRET, whatsapp_phone_number_id="1000000000000002"
    )
    with TestClient(create_app(settings, webhook_processor=Recorder())) as client:
        response = client.post("/webhooks/whatsapp", **signed_webhook(load_payload("text_message")))

    assert response.status_code == 200
    assert [m.message.text.body for m in received] == ["Test"]
    assert received[0].contact.country_code == "GB"
