"""Fixtures for unit tests: no database, no network, no real clock.

Every test under tests/unit/ is marked `unit` automatically and runs with sockets disabled,
so a test that tries a real network call fails with SocketBlockedError. Unix sockets stay
allowed because asyncio's event loop uses one internally.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import respx
import time_machine
from pytest_socket import disable_socket, enable_socket

from app import config
from app.config import Settings

UNIT_DIR = Path(__file__).parent

FROZEN_NOW = datetime(2026, 1, 15, 9, 30, tzinfo=UTC)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if UNIT_DIR in item.path.parents:
            item.add_marker(pytest.mark.unit)


@pytest.fixture(autouse=True)
def _block_network() -> Iterator[None]:
    disable_socket(allow_unix_socket=True)
    yield
    enable_socket()


def unit_settings(**overrides: Any) -> Settings:
    """Settings that never point at a real service. Pass keyword overrides to change any field."""
    values: dict[str, Any] = {
        "app_env": "test",
        "database_url": "sqlite+aiosqlite://",
        "whatsapp_graph_base_url": "https://graph.test",
        "whatsapp_api_version": "v21.0",
        "whatsapp_phone_number_id": "1234567890",
        "whatsapp_business_account_id": "9876543210",
        "whatsapp_access_token": "test-access-token",
        "whatsapp_app_secret": "test-app-secret",
        "whatsapp_webhook_verify_token": "test-verify-token",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def settings() -> Settings:
    return unit_settings()


@pytest.fixture
def override_settings(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    """Make `get_settings()` return custom settings for the rest of the test.

    Usage: `override_settings(whatsapp_app_secret="other")`.
    """

    def _override(**overrides: Any) -> Settings:
        custom = unit_settings(**overrides)
        monkeypatch.setattr(config, "get_settings", lambda: custom)
        return custom

    return _override


@pytest.fixture
def frozen_clock() -> Iterator[time_machine.Coordinates]:
    """Freeze time at FROZEN_NOW. Call `frozen_clock.shift(seconds)` to move it forward."""
    with time_machine.travel(FROZEN_NOW, tick=False) as traveller:
        yield traveller


@pytest.fixture
def graph_api(settings: Settings) -> Iterator[respx.MockRouter]:
    """Mock the WhatsApp Graph API for httpx clients.

    Routes are relative to `{base_url}/{api_version}`. Any httpx request that isn't mocked
    raises, so a missing route fails the test instead of reaching the internet.
    """
    base_url = f"{settings.whatsapp_graph_base_url}/{settings.whatsapp_api_version}"
    with respx.mock(base_url=base_url, assert_all_mocked=True, assert_all_called=False) as router:
        yield router
