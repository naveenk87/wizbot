"""Headers for authenticated API requests.

The messaging API has no client authentication yet: the WhatsApp webhook is authenticated by its
signature (see tests.support.whatsapp), and admin users sign in to apps/admin. When an
authenticated API route lands, make `auth_headers` produce what it checks (an API key or a test
JWT signed with the test settings' secret) and every test using it keeps working.
"""

from __future__ import annotations

TEST_API_TOKEN = "test-api-token"


def auth_headers(token: str = TEST_API_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
