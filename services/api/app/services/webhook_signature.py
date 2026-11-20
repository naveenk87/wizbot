"""Verify the X-Hub-Signature-256 header Meta sends with every WhatsApp webhook call.

Meta signs the raw request body with HMAC-SHA256 using the app secret, and sends
``sha256=<hex digest>``. See
https://developers.facebook.com/docs/graph-api/webhooks/getting-started#validate-payloads
"""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_PREFIX = "sha256="


def compute_signature(app_secret: str, body: bytes) -> str:
    digest = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def is_valid_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """True when ``header`` is the signature of ``body``. Always False without a secret."""
    if not app_secret or not header or not header.startswith(SIGNATURE_PREFIX):
        return False
    return hmac.compare_digest(compute_signature(app_secret, body), header)
