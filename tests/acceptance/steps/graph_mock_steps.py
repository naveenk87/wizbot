"""Steps for the recording WhatsApp Graph API mock (graph_mock/app.py)."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
from pytest_bdd import given, parsers, then, when

# Matches WHATSAPP_PHONE_NUMBER_ID in docker-compose.yml.
PHONE_NUMBER_ID = "100000000000001"


def recorded_calls(graph_mock: httpx.Client, path: str | None = None) -> list[dict[str, Any]]:
    params = {"path": path} if path else None
    response = graph_mock.get("/__mock/calls", params=params)
    response.raise_for_status()
    return response.json()


def wait_for_calls(graph_mock: httpx.Client, path: str, count: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    """The API may send messages asynchronously, so poll briefly before asserting."""
    deadline = time.monotonic() + timeout
    calls = recorded_calls(graph_mock, path)
    while len(calls) < count and time.monotonic() < deadline:
        time.sleep(0.2)
        calls = recorded_calls(graph_mock, path)
    return calls


@given(parsers.parse("WhatsApp will reject the next send with status {status:d}"))
def stub_send_failure(graph_mock: httpx.Client, status: int) -> None:
    graph_mock.post(
        "/__mock/stubs",
        json={
            "method": "POST",
            "path": f"/v21.0/{PHONE_NUMBER_ID}/messages",
            "status": status,
            "body": {"error": {"message": "Mocked failure", "code": 131000}},
        },
    ).raise_for_status()


def sent_messages(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Outgoing messages only: POST /{version}/{phone_id}/messages, excluding read receipts."""
    return [
        c for c in calls
        if c["method"] == "POST" and c["path"].endswith("/messages") and isinstance(c["body"], dict)
        and "to" in c["body"]
    ]


@given("the Graph API mock is running")
def graph_mock_is_running(graph_mock: httpx.Client) -> None:
    graph_mock.get("/__mock/health").raise_for_status()


@when(parsers.parse('a client sends the text "{text}" to "{to}" through the Graph API'))
def send_text_directly(graph_mock: httpx.Client, scenario_context: dict[str, Any], text: str, to: str) -> None:
    """Stands in for the API in harness self-tests; real scenarios trigger sends through the API."""
    scenario_context["response"] = graph_mock.post(
        f"/v21.0/{PHONE_NUMBER_ID}/messages",
        headers={"Authorization": "Bearer acceptance-test-token"},
        json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}},
    )


@then(parsers.parse("WhatsApp received {count:d} message"))
@then(parsers.parse("WhatsApp received {count:d} messages"))
def whatsapp_received_count(graph_mock: httpx.Client, count: int) -> None:
    sent = sent_messages(wait_for_calls(graph_mock, "/messages", count))
    assert len(sent) == count, f"expected {count} sent message(s), got {json.dumps(sent, indent=2)}"


@then(parsers.parse('WhatsApp received a text message to "{to}" containing "{text}"'))
def whatsapp_received_text(graph_mock: httpx.Client, to: str, text: str) -> None:
    calls = sent_messages(wait_for_calls(graph_mock, "/messages", 1))
    for call in calls:
        body = call["body"] or {}
        if body.get("to") == to and text in (body.get("text") or {}).get("body", ""):
            return
    raise AssertionError(f"no text message to {to} containing {text!r}; calls: {json.dumps(calls, indent=2)}")


@then("WhatsApp received no messages")
def whatsapp_received_none(graph_mock: httpx.Client) -> None:
    time.sleep(0.5)
    calls = sent_messages(recorded_calls(graph_mock, "/messages"))
    assert calls == [], f"expected no calls, got {json.dumps(calls, indent=2)}"
