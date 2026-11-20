import json

import pytest

from app.services.webhook_signature import compute_signature, is_valid_signature
from tests.unit.factories import WhatsAppWebhookPayloadFactory

SECRET = "test-app-secret"


@pytest.fixture
def body() -> bytes:
    return json.dumps(WhatsAppWebhookPayloadFactory()).encode()


def test_signature_matches_known_hmac_sha256():
    # echo -n 'hello' | openssl dgst -sha256 -hmac 'secret'
    assert compute_signature("secret", b"hello") == (
        "sha256=88aab3ede8d3adf94d26ab90d3bafd4a2083070c3bcce9c014ee04a443847c0b"
    )


def test_valid_signature_is_accepted(body):
    assert is_valid_signature(SECRET, body, compute_signature(SECRET, body))


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha1=abc",
        "sha256=" + "0" * 64,
        compute_signature("another-secret", b"{}"),
    ],
    ids=["missing", "empty", "wrong-algorithm", "wrong-digest", "wrong-secret"],
)
def test_invalid_signatures_are_rejected(body, header):
    assert not is_valid_signature(SECRET, body, header)


def test_tampered_body_is_rejected(body):
    header = compute_signature(SECRET, body)
    assert not is_valid_signature(SECRET, body + b" ", header)


def test_empty_app_secret_never_validates(body):
    assert not is_valid_signature("", body, compute_signature("", body))


def test_factory_builds_unique_messages():
    first, second = (
        WhatsAppWebhookPayloadFactory()["entry"][0]["changes"][0]["value"]["messages"][0]
        for _ in range(2)
    )
    assert first["id"] != second["id"]
    assert "from" in first and "sender" not in first
