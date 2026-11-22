"""Example API test: a real HTTP call to /health against the Postgres test database.

Purpose:
    The simplest API test, to copy when writing new ones.

How it is used:
    Run with `make test-api`. Uses the api_client fixture from tests/api/conftest.py.

Contents:
    /health returns 200 with database "ok" on Postgres, and an X-Request-ID header.
"""


async def test_health_reports_postgres_ok(api_client):
    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "wizbot-api", "database": "ok"}
    assert response.headers["X-Request-ID"]
