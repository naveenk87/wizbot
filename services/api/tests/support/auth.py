"""Headers for authenticated API requests.

The /v1 conversations API (WIZ-11) takes a service key from API_SERVICE_KEYS as a bearer token,
plus X-Business-Id naming the business the caller acts for (see app.api.auth). The test
settings (tests.conftest.make_settings) configure TEST_API_TOKEN as the one valid key.

How it is used:
    tests/api/conftest.py's auth_client fixture sends auth_headers() on every request; tests
    pass business_id= to act for another business.

Contents:
    TEST_API_TOKEN: the service key the test settings accept.
    TEST_BUSINESS_ID: the business auth_headers() acts for by default.
    auth_headers(token, business_id): Authorization: Bearer and X-Business-Id headers.
"""

from __future__ import annotations

TEST_API_TOKEN = "test-api-token"
TEST_BUSINESS_ID = "shop"


def auth_headers(
    token: str = TEST_API_TOKEN, business_id: str | None = TEST_BUSINESS_ID
) -> dict[str, str]:
    """Headers that authenticate a test request for business_id (omitted when None)."""
    headers = {"Authorization": f"Bearer {token}"}
    if business_id is not None:
        headers["X-Business-Id"] = business_id
    return headers
