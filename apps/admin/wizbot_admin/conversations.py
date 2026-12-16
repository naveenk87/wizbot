"""Client for the messaging API's conversation endpoints, used by the Chats page (WIZ-27).

Purpose:
    The messaging API (services/api, WIZ-11) owns contacts, conversations, messages and media.
    The admin never reads those tables itself: it checks its own session, then calls the API
    server side with a service key (Authorization: Bearer) and the business to scope to
    (X-Business-Id). The API answers 404 for another business's conversation or media, so a
    signed-in admin can only ever see their own business's chats.

How it is used:
    wizbot_admin.main builds one ConversationsClient from Settings (api_base_url,
    api_service_key) and keeps it on app.state.conversations. Tests pass their own, built on an
    httpx.MockTransport (see tests/test_chats.py).

Contents:
    ConversationsUnavailable: the API can't be reached or answered with an unexpected error.
    ConversationNotFound: no such conversation or media for this business (the API's 404).
    MediaNotReady: the media file hasn't been downloaded yet (the API's 409).
    Page: one page of items plus the cursor for the next one.
    ConversationsClient: conversations(), conversation(), messages(), media(), open_media(),
        the customer stage calls stage(), set_stage(), stage_events() (WIZ-39), and the
        customer summary calls summary(), put_summary(), patch_summary(), delete_summary()
        and messages_since() (WIZ-38), and the auto-reply switch calls auto_replies(),
        set_auto_replies() and set_auto_reply_paused() (WIZ-40), set_ai_history_cleared()
        (WIZ-43), availability(), refresh_availability() and availability_check()
        (WIZ-47), and guest_details(), patch_guest_details() and delete_guest_details()
        (WIZ-75).
    is_uuid(value): whether a path segment is a UUID, checked before it goes into an API URL.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


class ConversationsUnavailable(Exception):
    """The messaging API can't be reached, or answered with an unexpected status."""


class ConversationNotFound(Exception):
    """The API has no such conversation or media for this business."""


class MediaNotReady(Exception):
    """The media file exists but hasn't been downloaded from WhatsApp yet."""


@dataclass
class Page:
    """One page of items, oldest-to-newest or newest-first as the call says, and the next cursor."""

    items: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None


def is_uuid(value: str) -> bool:
    """Whether value is a UUID. IDs are checked before they become part of an API path."""
    try:
        uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


class ConversationsClient:
    """Reads one business's conversations, messages and media from the messaging API."""

    def __init__(
        self,
        base_url: str,
        service_key: str,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        """Build a client for the API at base_url, authenticating with service_key."""
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout,
            headers={"Authorization": f"Bearer {service_key}", "Accept": "application/json"},
        )

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._http.close()

    def _get(self, business_id: str, path: str, params: dict[str, Any] | None = None) -> dict:
        clean = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        try:
            resp = self._http.get(path, params=clean, headers={"X-Business-Id": business_id})
        except httpx.HTTPError as exc:
            raise ConversationsUnavailable(str(exc)) from exc
        if resp.status_code == 404:
            raise ConversationNotFound(path)
        if resp.status_code == 409:
            raise MediaNotReady(path)
        if resp.status_code != 200:
            raise ConversationsUnavailable(f"GET {path} returned {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise ConversationsUnavailable(f"GET {path} returned invalid JSON") from exc

    def _put(self, business_id: str, path: str, body: dict[str, Any]) -> dict:
        return self._send("PUT", business_id, path, body)

    def _send(
        self, method: str, business_id: str, path: str, body: dict[str, Any] | None = None
    ) -> dict:
        try:
            resp = self._http.request(
                method, path, json=body, headers={"X-Business-Id": business_id}
            )
        except httpx.HTTPError as exc:
            raise ConversationsUnavailable(str(exc)) from exc
        if resp.status_code == 404:
            raise ConversationNotFound(path)
        if resp.status_code == 204:
            return {}
        if resp.status_code != 200:
            raise ConversationsUnavailable(f"{method} {path} returned {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise ConversationsUnavailable(f"{method} {path} returned invalid JSON") from exc

    def conversations(
        self, business_id: str, cursor: str | None = None, q: str | None = None, limit: int = 30
    ) -> Page:
        """One page of conversations, newest activity first, optionally filtered by name/number."""
        data = self._get(
            business_id, "/v1/conversations", {"limit": limit, "cursor": cursor, "q": q}
        )
        return Page(list(data.get("items") or []), data.get("next_cursor"))

    def conversation(self, business_id: str, conversation_id: str) -> dict:
        """One conversation with its contact, for the conversation header and details panel."""
        if not is_uuid(conversation_id):
            raise ConversationNotFound(conversation_id)
        return self._get(business_id, f"/v1/conversations/{conversation_id}")

    def messages(
        self, business_id: str, conversation_id: str, cursor: str | None = None, limit: int = 50
    ) -> Page:
        """The latest page of messages (or the older page at cursor), returned oldest to newest.

        next_cursor points at the page of older messages, for loading on scroll up.
        """
        if not is_uuid(conversation_id):
            raise ConversationNotFound(conversation_id)
        data = self._get(
            business_id,
            f"/v1/conversations/{conversation_id}/messages",
            {"limit": limit, "cursor": cursor, "order": "desc"},
        )
        items = list(data.get("items") or [])
        items.reverse()
        return Page(items, data.get("next_cursor"))

    def media(self, business_id: str, media_id: str) -> dict:
        """A media file's details and a short-lived URL to fetch it from."""
        if not is_uuid(media_id):
            raise ConversationNotFound(media_id)
        return self._get(business_id, f"/v1/media/{quote(media_id)}")

    # ----- Customer stages (WIZ-39) -----

    def stage(self, business_id: str, contact_id: str) -> dict:
        """The contact's stage: {stage, label, check_in, check_out, changed_at, changed_by,
        source}; enquirer with nulls when the business never set one."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        return self._get(business_id, f"/v1/contacts/{contact_id}/stage")

    def set_stage(
        self,
        business_id: str,
        contact_id: str,
        stage: str,
        check_in: str | None = None,
        check_out: str | None = None,
        changed_by: str | None = None,
    ) -> dict:
        """Set the contact's stage and confirmed dates (ISO dates or None); returns the stage."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        body = {
            "stage": stage,
            "check_in": check_in,
            "check_out": check_out,
            "changed_by": changed_by,
        }
        return self._put(business_id, f"/v1/contacts/{contact_id}/stage", body)

    def stage_events(self, business_id: str, contact_id: str) -> list[dict]:
        """The contact's stage changes, newest first."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        data = self._get(business_id, f"/v1/contacts/{contact_id}/stage/events")
        return list(data.get("items") or [])

    def messages_since(
        self,
        business_id: str,
        conversation_id: str,
        after_message_id: str | None,
        max_messages: int = 200,
        page_size: int = 50,
    ) -> tuple[list[dict], bool]:
        """The messages after `after_message_id` (all when None), oldest first, at most
        `max_messages` (the newest ones), and whether that is all of them.

        Pages back from the newest message until it meets `after_message_id`. When that
        message isn't found within `max_messages`, the newest `max_messages` are returned
        with False.
        """
        found: list[dict] = []
        cursor = None
        while len(found) < max_messages:
            page = self.messages(business_id, conversation_id, cursor=cursor, limit=page_size)
            for item in reversed(page.items):  # newest first
                if after_message_id and item.get("id") == after_message_id:
                    found.reverse()
                    return found, True
                found.append(item)
            if not page.next_cursor:
                found.reverse()
                return found[-max_messages:], after_message_id is None
            cursor = page.next_cursor
        found.reverse()
        return found[-max_messages:], False

    # ----- Customer summaries (WIZ-38) -----

    def summary(self, business_id: str, contact_id: str) -> dict | None:
        """The contact's stored summary ({data, summarised_through_message_id, summarised_at,
        model, admin_edited_fields, ...}), or None when there is none yet."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        try:
            return self._get(business_id, f"/v1/contacts/{contact_id}/summary")
        except ConversationNotFound:
            return None

    def put_summary(
        self,
        business_id: str,
        contact_id: str,
        data: dict[str, Any],
        summarised_through_message_id: str | None = None,
        model: str | None = None,
        summarised_at: str | None = None,
    ) -> dict:
        """Store a generated summary; the API keeps admin-edited fields. Returns it."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        body = {
            "data": data,
            "summarised_through_message_id": summarised_through_message_id,
            "model": model,
            "summarised_at": summarised_at,
        }
        return self._send("PUT", business_id, f"/v1/contacts/{contact_id}/summary", body)

    def patch_summary(self, business_id: str, contact_id: str, changes: dict[str, Any]) -> dict:
        """Apply an admin's corrections (they become admin-edited). Returns the summary."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        return self._send("PATCH", business_id, f"/v1/contacts/{contact_id}/summary", changes)

    def delete_summary(self, business_id: str, contact_id: str) -> None:
        """Clear the contact's summary."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        self._send("DELETE", business_id, f"/v1/contacts/{contact_id}/summary")

    # ----- Guest details (WIZ-75) -----

    def guest_details(self, business_id: str, contact_id: str) -> dict | None:
        """The contact's guest details ({data, admin_edited_fields, ...}), or None when there
        are none yet."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        try:
            return self._get(business_id, f"/v1/contacts/{contact_id}/guest-details")
        except ConversationNotFound:
            return None

    def patch_guest_details(
        self, business_id: str, contact_id: str, changes: dict[str, Any]
    ) -> dict:
        """Apply an admin's corrections (they become admin-edited). Returns the details."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        path = f"/v1/contacts/{contact_id}/guest-details"
        return self._send("PATCH", business_id, path, changes)

    def delete_guest_details(self, business_id: str, contact_id: str) -> None:
        """Clear the contact's guest details."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        self._send("DELETE", business_id, f"/v1/contacts/{contact_id}/guest-details")

    # ----- Availability (WIZ-47) -----

    def availability(self, business_id: str) -> dict:
        """The business's cached MeruSync rooms (GET /v1/availability): {enabled, status,
        book_url, fetched_at, age_seconds, feeds: [one per unit, with blocked and rates]}."""
        return self._get(business_id, "/v1/availability")

    def refresh_availability(self, business_id: str) -> dict:
        """Fetch the business's rooms now; returns the same JSON as availability()."""
        return self._send("POST", business_id, "/v1/availability/refresh")

    def availability_check(self, business_id: str, contact_id: str) -> dict | None:
        """The contact's last availability check made for an auto-reply, or None."""
        if not is_uuid(contact_id):
            raise ConversationNotFound(contact_id)
        try:
            return self._get(business_id, f"/v1/contacts/{contact_id}/availability-check")
        except ConversationNotFound:
            return None

    # ----- Auto-replies (WIZ-40) -----

    def auto_replies(self, business_id: str) -> dict:
        """The business's auto-reply switch: {enabled, globally_enabled, updated_at,
        updated_by}; off when never set."""
        return self._get(business_id, "/v1/auto-replies")

    def set_auto_replies(
        self, business_id: str, enabled: bool, updated_by: str | None = None
    ) -> dict:
        """Turn the business's auto-replies on or off; returns the switch."""
        return self._put(
            business_id, "/v1/auto-replies", {"enabled": enabled, "updated_by": updated_by}
        )

    def set_auto_reply_paused(self, business_id: str, conversation_id: str, paused: bool) -> dict:
        """Pause or resume auto-replies for one conversation; returns {conversation_id, paused}."""
        if not is_uuid(conversation_id):
            raise ConversationNotFound(conversation_id)
        return self._put(
            business_id, f"/v1/conversations/{conversation_id}/auto-reply", {"paused": paused}
        )

    def set_ai_history_cleared(
        self,
        business_id: str,
        conversation_id: str,
        cleared: bool,
        *,
        changed_by: str | None = None,
    ) -> dict:
        """Clear (True) or restore (False) the chat history the AI gets for one conversation
        (WIZ-43); messages and the customer summary are kept. Returns {conversation_id,
        history_cleared_at, history_cleared_by}."""
        if not is_uuid(conversation_id):
            raise ConversationNotFound(conversation_id)
        body = {"cleared": cleared, "changed_by": changed_by}
        return self._put(business_id, f"/v1/conversations/{conversation_id}/ai-history", body)

    def open_media(self, url: str) -> httpx.Response:
        """Start streaming a media file the API serves itself (local storage).

        Only paths on the API under /v1/media/ are allowed, so a URL in a response can't make
        the admin fetch anything else. The caller must close the response.
        """
        parts = urlsplit(url)
        if parts.scheme or parts.netloc or not parts.path.startswith("/v1/media/"):
            raise ConversationsUnavailable("unexpected media URL")
        try:
            req = self._http.build_request("GET", url)
            resp = self._http.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise ConversationsUnavailable(str(exc)) from exc
        if resp.status_code != 200:
            resp.close()
            if resp.status_code in (403, 404, 410):
                raise ConversationNotFound(url)
            raise ConversationsUnavailable(f"media content returned {resp.status_code}")
        return resp
