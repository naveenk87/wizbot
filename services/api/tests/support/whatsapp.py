"""WhatsApp Cloud API webhook payload fixtures and request signing.

Payloads live in tests/fixtures/whatsapp/<name>.json. Load one, adjust it, then sign it:

    payload = load_payload("text_message", text="Do you deliver?", wa_id="447700900999")
    response = await api_client.post("/webhooks/whatsapp", **signed_webhook(payload))

How it is used:
    Imported by the webhook and storage tests in tests/ and tests/api/.

Contents:
    TEST_APP_SECRET: the app secret the API test app is configured with.
    payload_names(): every fixture name.
    load_payload(name, ...): a fresh copy of a fixture, with common fields replaced.
    change_value(payload): the entry[0].changes[0].value object.
    encode(payload), signed_webhook(payload): the exact body bytes, and httpx post() kwargs.
"""

from __future__ import annotations

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

from app.services.whatsapp_signature import SIGNATURE_HEADER, compute_signature

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "whatsapp"

# The app secret the API test app is configured with; signatures made with it are valid.
TEST_APP_SECRET = "test-app-secret"


def payload_names() -> list[str]:
    """Every payload fixture name, e.g. ["image_message", "status_update", "text_message"]."""
    return sorted(p.stem for p in FIXTURES_DIR.glob("*.json"))


@cache
def _read(name: str) -> dict[str, Any]:
    path = FIXTURES_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"No WhatsApp payload fixture {name!r}; have {payload_names()}")
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def change_value(payload: dict[str, Any]) -> dict[str, Any]:
    """The `entry[0].changes[0].value` object, where messages and statuses live."""
    value: dict[str, Any] = payload["entry"][0]["changes"][0]["value"]
    return value


def load_payload(
    name: str,
    *,
    text: str | None = None,
    wa_id: str | None = None,
    message_id: str | None = None,
    phone_number_id: str | None = None,
) -> dict[str, Any]:
    """A fresh copy of a payload fixture, with the common fields optionally replaced.

    text: the text message body. wa_id: the customer's number (sender, contact and status
    recipient). message_id: the message or status `id`. phone_number_id: the business number.
    """
    payload = copy.deepcopy(_read(name))
    value = change_value(payload)
    if phone_number_id is not None:
        value["metadata"]["phone_number_id"] = phone_number_id
    for message in value.get("messages", []):
        if text is not None:
            if message["type"] != "text":
                raise ValueError(f"text= only applies to text messages, not {message['type']}")
            message["text"]["body"] = text
        if wa_id is not None:
            message["from"] = wa_id
        if message_id is not None:
            message["id"] = message_id
    for contact in value.get("contacts", []):
        if wa_id is not None:
            contact["wa_id"] = wa_id
    for status in value.get("statuses", []):
        if wa_id is not None:
            status["recipient_id"] = wa_id
        if message_id is not None:
            status["id"] = message_id
    return payload


def encode(payload: dict[str, Any]) -> bytes:
    """Compact JSON bytes for `payload`, as signed and sent."""
    return json.dumps(payload, separators=(",", ":")).encode()


def signed_webhook(
    payload: dict[str, Any] | bytes, *, app_secret: str = TEST_APP_SECRET
) -> dict[str, Any]:
    """Keyword arguments for httpx `post()`: the exact body and its valid signature header.

    The body is sent as raw bytes because the signature covers those bytes; re-serialising the
    JSON would change them.
    """
    body = payload if isinstance(payload, bytes) else encode(payload)
    return {
        "content": body,
        "headers": {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: compute_signature(body, app_secret),
        },
    }
