"""Signatures on WhatsApp Cloud API webhook calls.

Purpose:
    Meta signs each webhook POST with an HMAC-SHA256 of the raw request body, keyed with the app
    secret, and sends it as `X-Hub-Signature-256: sha256=<hex digest>`. This module makes and
    checks that header value.

How it is used:
    The test helpers in tests.support.whatsapp sign payloads with compute_signature(), and the
    probe route in tests/api/test_webhook_example.py checks them with is_valid_signature(). The
    webhook endpoint itself uses app.services.whatsapp_webhook.signature_is_valid, which applies
    the same rule. Tested in tests/test_whatsapp_signature.py.

Contents:
    SIGNATURE_HEADER: the header name, "X-Hub-Signature-256".
    compute_signature(body, app_secret): the header value for a body.
    is_valid_signature(body, header_value, app_secret): True if the header matches the body.
"""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_HEADER = "X-Hub-Signature-256"
_PREFIX = "sha256="


def compute_signature(body: bytes, app_secret: str) -> str:
    """The `X-Hub-Signature-256` header value for `body`."""
    digest = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{_PREFIX}{digest}"


def is_valid_signature(body: bytes, header_value: str | None, app_secret: str) -> bool:
    """True when `header_value` is the signature of `body` under `app_secret`."""
    if not app_secret or not header_value or not header_value.startswith(_PREFIX):
        return False
    return hmac.compare_digest(compute_signature(body, app_secret), header_value)
