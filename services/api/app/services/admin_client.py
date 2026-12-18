"""Calls from services/api to the admin app's internal endpoints (WIZ-40).

Purpose:
    The knowledge base, the model registry and answer_question live in apps/admin; messages,
    stages and summaries live here. So the auto-reply worker builds the context here and asks
    the admin for the reply text with POST /internal/replies, then (after a sent reply) asks
    it to refresh the customer summary with POST /internal/contacts/{id}/summary/refresh.
    Both send `Authorization: Bearer <ADMIN_INTERNAL_KEY>`. The admin never sends anything
    itself, and nothing here logs message text.

How it is used:
    The lifespan in app.main builds AdminClient(http, base_url=ADMIN_BASE_URL,
    key=ADMIN_INTERNAL_KEY, timeout=ANSWER_TIMEOUT_SECONDS + margin) for the ReplyWorker.
    Tests use a fake AnswerSource instead (tests/support/auto_reply.py), or an httpx
    MockTransport (tests/test_admin_client.py).

Contents:
    AdminUnavailable: the admin can't be reached, refused the key, or answered badly.
    AdminAnswer: the admin's answer: status, reply_text, question_id, model, handoff_reason.
    AnswerSource: what the worker needs (reply, refresh_summary); AdminClient implements it.
    AdminClient: the httpx implementation.
    TIMEOUT_MARGIN_SECONDS: added to ANSWER_TIMEOUT_SECONDS for the reply call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

TIMEOUT_MARGIN_SECONDS = 5.0


class AdminUnavailable(Exception):
    """The admin can't be reached, refused the key, or answered with something unexpected."""


@dataclass(frozen=True)
class AdminAnswer:
    """The admin's answer to one burst of customer messages."""

    status: str
    reply_text: str = ""
    question_id: str | None = None
    model: str | None = None
    # WIZ-47: the availability check the admin made for this reply, if any.
    availability: dict[str, Any] | None = None
    # WIZ-52: on a first reply with no answer, the welcome sentence to put before the fallback.
    greeting: str = ""
    # WIZ-75: the guest details the admin read for this reply (dates, party, chosen rooms).
    guest_details: dict[str, Any] | None = None
    # WIZ-77: with status "handoff", why the customer needs a person (asked_for_human, rude,
    # agitated, unhappy_with_reply).
    handoff_reason: str | None = None


class AnswerSource(Protocol):
    """Where the worker gets answers and summary refreshes from."""

    async def reply(self, body: dict[str, Any]) -> AdminAnswer:
        """The answer for a POST /internal/replies body. Raises AdminUnavailable."""
        ...

    async def refresh_summary(self, contact_id: str, body: dict[str, Any]) -> None:
        """Ask for a background summary refresh. Raises AdminUnavailable."""
        ...


class AdminClient:
    """AnswerSource over HTTP, with a shared httpx.AsyncClient."""

    def __init__(self, http: httpx.AsyncClient, *, base_url: str, key: str, timeout: float) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.timeout = timeout

    async def _post(self, path: str, body: dict[str, Any], wait: float) -> httpx.Response:
        if not self.key:
            raise AdminUnavailable("ADMIN_INTERNAL_KEY is not set")
        try:
            return await self.http.post(
                f"{self.base_url}{path}",
                json=body,
                headers={"Authorization": f"Bearer {self.key}"},
                timeout=wait,
            )
        except httpx.TimeoutException as exc:
            raise AdminUnavailable(f"POST {path} timed out") from exc
        except httpx.HTTPError as exc:
            raise AdminUnavailable(f"POST {path} failed: {type(exc).__name__}") from exc

    async def reply(self, body: dict[str, Any]) -> AdminAnswer:
        """POST /internal/replies and read {status, reply_text, question_id, model,
        availability, greeting, guest_details, handoff_reason}."""
        resp = await self._post("/internal/replies", body, self.timeout)
        if resp.status_code != 200:
            raise AdminUnavailable(f"POST /internal/replies returned {resp.status_code}")
        try:
            data = resp.json()
            return AdminAnswer(
                status=str(data["status"]),
                reply_text=str(data.get("reply_text") or ""),
                question_id=str(data["question_id"]) if data.get("question_id") else None,
                model=data.get("model"),
                availability=(
                    data["availability"] if isinstance(data.get("availability"), dict) else None
                ),
                greeting=str(data.get("greeting") or ""),
                guest_details=(
                    data["guest_details"] if isinstance(data.get("guest_details"), dict) else None
                ),
                handoff_reason=(
                    str(data["handoff_reason"]) if data.get("handoff_reason") else None
                ),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise AdminUnavailable("POST /internal/replies returned an unexpected body") from exc

    async def refresh_summary(self, contact_id: str, body: dict[str, Any]) -> None:
        """POST /internal/contacts/{contact_id}/summary/refresh; the admin answers 202."""
        path = f"/internal/contacts/{contact_id}/summary/refresh"
        resp = await self._post(path, body, 10.0)
        if resp.status_code not in (200, 202):
            raise AdminUnavailable(f"POST {path} returned {resp.status_code}")
