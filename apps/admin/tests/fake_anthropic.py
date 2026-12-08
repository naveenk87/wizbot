"""A fake Anthropic Messages API on an httpx2.MockTransport, for the Claude provider tests (WIZ-35).

Purpose:
    Lets the tests run the real ChatAnthropic and Anthropic SDK clients without an API key or
    network. It answers POST /v1/messages with a canned whole (non-streamed) reply and records
    each request body and its headers, so tests can check the model ID, max_tokens, effort and
    that no sampling parameters are sent. CI never needs ANTHROPIC_API_KEY.

How it is used:
    fake = FakeAnthropic(); registry = load_registry(settings, anthropic_transport=fake.transport).
    Set fake.fail_status (e.g. 401, 429, 500), fake.timeout or fake.delay to make it fail or stall.

Contents:
    FakeAnthropic: the fake server (transport, requests, headers, reply).
    TEST_KEY: the API key the tests configure.
"""

from __future__ import annotations

import json
import time

import httpx2

TEST_KEY = "sk-ant-test-0000000000000000"

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


class FakeAnthropic:
    """Serves /v1/messages; records requests; can fail, time out or stall on demand."""

    def __init__(self, reply: str = "Checkout is at 11am [1]."):
        """`reply` is the text of every successful answer."""
        self.reply = reply
        self.stop_reason = "end_turn"  # "max_tokens" for a cut-off reply (WIZ-55)
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.fail_status: int | None = None
        self.timeout = False
        self.delay = 0.0
        self.transport = httpx2.MockTransport(self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.headers.append(dict(request.headers))
        if self.timeout:
            raise httpx2.ReadTimeout("timed out", request=request)
        if self.delay:
            time.sleep(self.delay)
        if request.url.path != "/v1/messages":
            error = {"type": "error", "error": {"type": "not_found_error"}}
            return httpx2.Response(404, json=error)
        body = json.loads(request.content)
        self.requests.append(body)
        if self.fail_status:
            kind = _ERROR_TYPES.get(self.fail_status, "api_error")
            return httpx2.Response(
                self.fail_status,
                json={"type": "error", "error": {"type": kind, "message": f"fake {kind}"}},
                # Tell the SDK not to retry, so failure tests don't wait for its back-off.
                headers={"x-should-retry": "false"},
            )
        return httpx2.Response(
            200,
            json={
                "id": f"msg_test_{len(self.requests)}",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": self.reply}],
                "stop_reason": self.stop_reason,
                "stop_sequence": None,
                "usage": {"input_tokens": 120, "output_tokens": 12},
            },
        )
