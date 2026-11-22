"""Headers for authenticated API requests.

The messaging API has no client authentication yet: the WhatsApp webhook is authenticated by its
signature (see tests.support.whatsapp), and admin users sign in to apps/admin. When an
authenticated API route lands, make `auth_headers` produce what it checks (an API key or a test
JWT signed with the test settings' secret) and every test using it keeps working.

How it is used:
    tests/api/conftest.py's auth_client fixture sends auth_headers() on every request.

Contents:
    TEST_API_TOKEN: the placeholder token.
    auth_headers(token): an Authorization: Bearer header.
"""

from __future__ import annotations

TEST_API_TOKEN = "test-api-token"


def auth_headers(token: str = TEST_API_TOKEN) -> dict[str, str]:
    """Headers that authenticate a test request (a bearer token for now)."""
    return {"Authorization": f"Bearer {token}"}
