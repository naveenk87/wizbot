from types import SimpleNamespace

from app.db import get_session, make_engine, make_sessionmaker
from app.main import create_app


def test_create_app_registers_routes_and_settings(settings):
    app = create_app(settings)
    assert app.state.settings is settings
    assert "/health" in app.openapi()["paths"]


async def test_lifespan_creates_and_disposes_engine(settings):
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert app.state.engine.url.drivername == "sqlite+aiosqlite"
        assert app.state.sessionmaker is not None


async def test_get_session_yields_one_session_per_request():
    engine = make_engine("sqlite+aiosqlite://")
    state = SimpleNamespace(sessionmaker=make_sessionmaker(engine))
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    sessions = get_session(request)
    session = await anext(sessions)
    assert session.bind is engine
    await sessions.aclose()
    await engine.dispose()
