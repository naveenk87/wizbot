"""Health route tested as a plain coroutine, with the database engine mocked out."""

from types import SimpleNamespace

from fastapi import Response

from app.api.health import health


def request_with_engine(mocker, *, fails: bool = False):
    conn = mocker.AsyncMock()
    if fails:
        conn.execute.side_effect = OSError("connection refused")
    engine = mocker.MagicMock()
    engine.connect.return_value.__aenter__.return_value = conn
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=engine))), conn


async def test_health_ok_when_database_answers(mocker):
    request, conn = request_with_engine(mocker)
    response = Response()
    result = await health(request, response)
    assert result.model_dump() == {"status": "ok", "service": "wizbot-api", "database": "ok"}
    assert response.status_code == 200
    conn.execute.assert_awaited_once()


async def test_health_degraded_with_503_when_database_fails(mocker):
    request, _ = request_with_engine(mocker, fails=True)
    response = Response()
    result = await health(request, response)
    assert (result.status, result.database) == ("degraded", "error")
    assert response.status_code == 503
