"""Example API test: a real HTTP call to /health against the Postgres test database."""


async def test_health_reports_postgres_ok(api_client):
    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "wizbot-api", "database": "ok"}
    assert response.headers["X-Request-ID"]
