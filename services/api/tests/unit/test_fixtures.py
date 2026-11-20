"""Examples of the shared unit fixtures. Copy these patterns into new tests."""

import socket
from datetime import UTC, datetime

import httpx
import pytest
from pytest_socket import SocketBlockedError


async def test_graph_api_mock_returns_canned_response(graph_api, settings):
    route = graph_api.post(f"/{settings.whatsapp_phone_number_id}/messages").respond(
        200, json={"messages": [{"id": "wamid.SENT1"}]}
    )
    async with httpx.AsyncClient(base_url=f"{settings.whatsapp_graph_base_url}/v21.0") as client:
        response = await client.post(f"/{settings.whatsapp_phone_number_id}/messages", json={})
    assert response.json()["messages"][0]["id"] == "wamid.SENT1"
    assert route.called


async def test_graph_api_mock_rejects_unmocked_requests(graph_api, settings):
    async with httpx.AsyncClient(base_url=f"{settings.whatsapp_graph_base_url}/v21.0") as client:
        with pytest.raises(Exception, match="not mocked"):
            await client.get("/me")


def test_real_network_calls_are_blocked():
    with pytest.raises(SocketBlockedError):
        socket.create_connection(("example.com", 443), timeout=1)


def test_frozen_clock_stops_and_moves_time(frozen_clock):
    assert datetime.now(UTC) == datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    frozen_clock.shift(60)
    assert datetime.now(UTC) == datetime(2026, 1, 15, 9, 31, tzinfo=UTC)
