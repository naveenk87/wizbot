"""An in-memory stand-in for the messaging API's conversation endpoints (WIZ-11).

Purpose:
    Lets the Chats page tests (WIZ-27) run without services/api. It answers the same paths with
    the same JSON shapes, scoping, ordering and cursors that WIZ-11 documents, through an
    httpx.MockTransport, and records every request so tests can check the auth headers.

How it is used:
    tests/test_chats.py builds a FakeConversationsApi, seeds it with add_contact() and
    add_message(), and passes api.client() to create_app(conversations=...).

Contents:
    SERVICE_KEY: the key the fake accepts.
    FakeConversationsApi: seed data plus a mock transport serving GET /v1/conversations,
    /v1/conversations/{id}, /v1/conversations/{id}/messages, /v1/media/{id} and its content,
    and the customer stage routes GET/PUT /v1/contacts/{id}/stage and .../stage/events
    (WIZ-39; contact.stage in conversation items), and GET/PUT/PATCH/DELETE
    /v1/contacts/{id}/summary (WIZ-38: PUT keeps admin-edited fields, PATCH marks them),
    /v1/contacts/{id}/guest-details (WIZ-75: GET, PATCH marks fields edited, DELETE), and
    GET/PUT /v1/auto-replies and PUT /v1/conversations/{id}/auto-reply (WIZ-40), and
    PUT /v1/conversations/{id}/ai-history (WIZ-43).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from wizbot_admin.conversations import ConversationsClient

SERVICE_KEY = "test-service-key"
BASE = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class FakeConversationsApi:
    """Seedable fake of the WIZ-11 endpoints. Cursors are plain offsets, opaque to the admin."""

    def __init__(self) -> None:
        """Start empty and healthy."""
        self.conversations: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.media: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.fail = False  # every request returns 500
        self.fail_stage = False  # only the stage routes return 500
        self.stages: dict[str, dict] = {}  # contact id -> stored stage (WIZ-39)
        self.stage_events: dict[str, list[dict]] = {}
        self.summaries: dict[str, dict] = {}  # contact id -> stored summary (WIZ-38)
        self.fail_summary = False  # only the summary routes return 500
        self.guest_details: dict[str, dict] = {}  # contact id -> stored details (WIZ-75)
        self.fail_guest_details = False  # only the guest details routes return 500
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        self._clock = BASE
        self.auto_replies: dict[str, dict] = {}  # business -> switch (WIZ-40)
        self.globally_enabled = True
        self.fail_auto_reply = False  # only the auto-reply routes return 500
        self.fail_ai_history = False  # only the AI history route returns 500 (WIZ-43)
        self.ai_history_calls: list[dict] = []  # PUT .../ai-history bodies (WIZ-43)
        # WIZ-47: business -> GET /v1/availability JSON; contact id -> last check.
        self.availability: dict[str, dict] = {}
        self.availability_checks: dict[str, dict] = {}
        self.availability_refreshes = 0
        self.fail_availability = False

    def client(self) -> ConversationsClient:
        """A ConversationsClient that talks to this fake."""
        return ConversationsClient(
            "http://api.test", SERVICE_KEY, transport=httpx.MockTransport(self.handle)
        )

    # ----- Seeding -----

    def add_contact(self, business: str, wa_id: str, name: str | None = None) -> str:
        """Add a contact and its conversation; returns the conversation id."""
        cid = str(uuid.uuid4())
        self.conversations[cid] = {
            "business": business,
            "id": cid,
            "contact": {"id": str(uuid.uuid4()), "wa_id": wa_id, "name": name},
            "created_at": _iso(self._clock),
            "last_message_at": _iso(self._clock),
        }
        self.messages[cid] = []
        return cid

    def add_message(
        self, conversation_id: str, text: str | None = "Hello", direction: str = "inbound",
        type: str = "text", status: str | None = None, media: dict | None = None,
        error: dict | None = None,
    ) -> dict:
        """Add a message a minute after the previous one, and bump the conversation."""
        self._clock += timedelta(minutes=1)
        msg = {
            "id": str(uuid.uuid4()),
            "conversation_id": conversation_id,
            "direction": direction,
            "type": type,
            "text": text,
            "sent_at": _iso(self._clock),
            "status": status or ("received" if direction == "inbound" else "sent"),
            "status_updated_at": None,
            "error": error,
            "media": None,
        }
        if media is not None:
            media = {"id": str(uuid.uuid4()), "status": "stored", "mime_type": "image/jpeg",
                     "filename": None, "size_bytes": 3, **media}
            self.media[media["id"]] = {**media, "business": self.conversations[conversation_id]["business"]}
            msg["media"] = {k: v for k, v in media.items() if k != "url"}
        self.messages[conversation_id].append(msg)
        self.conversations[conversation_id]["last_message_at"] = msg["sent_at"]
        return msg

    # ----- Serving -----

    def set_stage(self, contact_id: str, stage: str, source: str = "admin",
                  changed_by: str | None = None, check_in: str | None = None,
                  check_out: str | None = None) -> None:
        """Store a stage directly (as an admin or the schedule would), with its event."""
        old = self.stages.get(contact_id, {}).get("stage", "enquirer")
        self.stages[contact_id] = {
            "stage": stage, "check_in": check_in, "check_out": check_out,
            "changed_at": _iso(self.now), "changed_by": changed_by, "source": source,
        }
        if old != stage:
            self.stage_events.setdefault(contact_id, []).insert(0, {
                "id": str(uuid.uuid4()), "from_stage": old, "to_stage": stage,
                "to_label": stage, "source": source, "changed_by": changed_by,
                "at": _iso(self.now),
            })

    def _stage_out(self, contact_id: str) -> dict:
        row = self.stages.get(contact_id) or {
            "stage": "enquirer", "check_in": None, "check_out": None, "changed_at": None,
            "changed_by": None, "source": None,
        }
        return {**row, "label": row["stage"]}

    def _item(self, conv: dict) -> dict:
        msgs = self.messages[conv["id"]]
        last = msgs[-1] if msgs else None
        contact = conv["contact"]
        return {
            "id": conv["id"],
            "contact": {**contact, "stage": self._stage_out(contact["id"])["stage"]},
            "last_message_at": conv["last_message_at"],
            "auto_reply_paused": bool(conv.get("auto_reply_paused")),
            "auto_reply_paused_reason": conv.get("auto_reply_paused_reason"),
            "auto_reply_paused_at": conv.get("auto_reply_paused_at"),
            "history_cleared_at": conv.get("history_cleared_at"),
            "created_at": conv["created_at"],
            "last_message": (
                {k: last[k] for k in ("id", "direction", "type", "text", "sent_at", "status")}
                if last else None
            ),
        }

    @staticmethod
    def _page(items: list, params) -> dict:
        limit = int(params.get("limit", 50))
        start = int(params.get("cursor") or 0)
        chunk = items[start:start + limit]
        nxt = str(start + limit) if start + limit < len(items) else None
        return {"items": chunk, "next_cursor": nxt}

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request the way the WIZ-11 API does."""
        self.requests.append(request)
        path = request.url.path
        params = request.url.params
        if path.startswith("/v1/media/") and path.endswith("/content"):
            return httpx.Response(200, content=b"JPG", headers={"content-type": "image/jpeg"})
        if self.fail:
            return httpx.Response(500, json={"detail": "boom"})
        if request.headers.get("authorization") != f"Bearer {SERVICE_KEY}":
            return httpx.Response(401, json={"detail": "Not authenticated."})
        business = request.headers.get("x-business-id")
        if not business:
            return httpx.Response(401, json={"detail": "Missing X-Business-Id."})
        parts = path.strip("/").split("/")
        if parts[:2] == ["v1", "availability"] or parts[-1:] == ["availability-check"]:
            if self.fail_availability:
                return httpx.Response(500, json={"detail": "boom"})
            if parts[-1:] == ["availability-check"]:
                check = self.availability_checks.get(parts[2])
                if check is None:
                    return httpx.Response(404, json={"detail": "No availability check yet"})
                return httpx.Response(200, json=check)
            if parts[-1:] == ["refresh"]:
                self.availability_refreshes += 1
            snapshot = self.availability.get(business) or {
                "enabled": True, "status": "not_configured", "generated_at": _iso(self.now),
                "stale_after_minutes": 30, "fetched_at": None, "age_seconds": None, "feeds": [],
            }
            return httpx.Response(200, json=snapshot)
        if parts == ["v1", "auto-replies"]:
            if self.fail_auto_reply:
                return httpx.Response(500, json={"detail": "boom"})
            if request.method == "PUT":
                body = json.loads(request.content)
                self.auto_replies[business] = {
                    "enabled": body["enabled"], "updated_at": _iso(self.now),
                    "updated_by": body.get("updated_by"),
                }
            row = self.auto_replies.get(business) or {
                "enabled": False, "updated_at": None, "updated_by": None}
            return httpx.Response(200, json={**row, "globally_enabled": self.globally_enabled})
        if parts[:2] == ["v1", "conversations"]:
            convs = [c for c in self.conversations.values() if c["business"] == business]
            if len(parts) == 2:
                q = (params.get("q") or "").lower()
                if q:
                    convs = [c for c in convs if q in c["contact"]["wa_id"]
                             or q in (c["contact"]["name"] or "").lower()]
                convs.sort(key=lambda c: (c["last_message_at"], c["id"]), reverse=True)
                return httpx.Response(200, json=self._page([self._item(c) for c in convs], params))
            conv = next((c for c in convs if c["id"] == parts[2]), None)
            if conv is None:
                return httpx.Response(404, json={"detail": "Not found."})
            if len(parts) == 3:
                return httpx.Response(200, json=self._item(conv))
            if parts[3] == "auto-reply" and request.method == "PUT":
                if self.fail_auto_reply:
                    return httpx.Response(500, json={"detail": "boom"})
                conv["auto_reply_paused"] = bool(json.loads(request.content)["paused"])
                # WIZ-77: an admin's pause has reason admin; Resume clears the reason.
                conv["auto_reply_paused_reason"] = "admin" if conv["auto_reply_paused"] else None
                conv["auto_reply_paused_at"] = (
                    "2026-11-24T12:00:00Z" if conv["auto_reply_paused"] else None)
                return httpx.Response(
                    200, json={"conversation_id": conv["id"], "paused": conv["auto_reply_paused"]})
            if parts[3] == "ai-history" and request.method == "PUT":
                if self.fail_ai_history:
                    return httpx.Response(500, json={"detail": "boom"})
                body = json.loads(request.content)
                self.ai_history_calls.append(body)
                if body["cleared"]:
                    conv["history_cleared_at"] = "2026-12-07T19:00:00Z"
                    conv["history_cleared_by"] = body.get("changed_by")
                else:
                    conv["history_cleared_at"] = conv["history_cleared_by"] = None
                return httpx.Response(200, json={
                    "conversation_id": conv["id"],
                    "history_cleared_at": conv["history_cleared_at"],
                    "history_cleared_by": conv["history_cleared_by"],
                })
            if parts[3] == "messages":
                msgs = list(self.messages[conv["id"]])
                if params.get("order", "asc") == "desc":
                    msgs.reverse()
                return httpx.Response(200, json=self._page(msgs, params))
        if parts[:2] == ["v1", "contacts"] and len(parts) == 4 and parts[3] == "summary":
            return self._summary(request, parts[2], business)
        if parts[:2] == ["v1", "contacts"] and len(parts) == 4 and parts[3] == "guest-details":
            return self._guest_details(request, parts[2], business)
        if parts[:2] == ["v1", "contacts"] and len(parts) >= 4 and parts[3] == "stage":
            if self.fail_stage:
                return httpx.Response(500, json={"detail": "boom"})
            contact_id = parts[2]
            owned = any(c["contact"]["id"] == contact_id and c["business"] == business
                        for c in self.conversations.values())
            if not owned:
                return httpx.Response(404, json={"detail": "Contact not found"})
            if len(parts) == 5 and parts[4] == "events":
                return httpx.Response(200, json={"items": self.stage_events.get(contact_id, [])})
            if request.method == "PUT":
                body = json.loads(request.content)
                if body["check_in"] and body["check_out"] and body["check_out"] < body["check_in"]:
                    return httpx.Response(422, json={"detail": "check_out before check_in"})
                current = self._stage_out(contact_id)
                same = all(current[k] == body[k] for k in ("stage", "check_in", "check_out"))
                if not same:
                    self.set_stage(contact_id, body["stage"], "admin", body.get("changed_by"),
                                   body["check_in"], body["check_out"])
            return httpx.Response(200, json=self._stage_out(contact_id))
        if parts[:2] == ["v1", "media"] and len(parts) == 3:
            media = self.media.get(parts[2])
            if media is None or media["business"] != business:
                return httpx.Response(404, json={"detail": "Not found."})
            if media["status"] != "stored":
                return httpx.Response(409, json={"detail": "Not downloaded yet."})
            url = media.get("url") or f"/v1/media/{media['id']}/content?expires=1&signature=x"
            return httpx.Response(200, json={
                "id": media["id"], "mime_type": media["mime_type"], "filename": media["filename"],
                "size_bytes": media["size_bytes"], "url": url, "expires_at": _iso(BASE),
            })
        return httpx.Response(404, json={"detail": "Not found."})

    # ----- Customer summaries (WIZ-38) -----

    FIELDS = ("name", "looking_for", "address", "travelling_from", "stay", "party", "special_requests",
              "other_details", "language")

    def contact_id(self, conversation_id: str) -> str:
        """The contact id of a seeded conversation."""
        return self.conversations[conversation_id]["contact"]["id"]

    def set_summary(self, contact_id: str, data: dict, *, through: str | None = None,
                    edited: list[str] | None = None, at: datetime | None = None) -> None:
        """Store a summary directly, as the API would after a PUT."""
        full = {f: ([] if f in ("special_requests", "other_details") else None)
                for f in self.FIELDS}
        full.update(data)
        self.summaries[contact_id] = {
            "data": full, "summarised_through_message_id": through,
            "summarised_at": _iso(at or self.now), "model": "fake",
            "admin_edited_fields": list(edited or []),
            "created_at": _iso(self.now), "updated_at": _iso(self.now),
        }

    # ----- Guest details (WIZ-75) -----

    GUEST_FIELDS = ("name", "check_in", "check_out", "nights", "adults", "children",
                    "party_size", "selected_rooms", "special_requests")

    def set_guest_details(self, contact_id: str, data: dict,
                          edited: list[str] | None = None) -> None:
        """Store guest details directly, as the API would after a reply recorded them."""
        full = {f: ([] if f in ("selected_rooms", "special_requests") else None)
                for f in self.GUEST_FIELDS}
        full.update(data)
        self.guest_details[contact_id] = {
            "data": full, "admin_edited_fields": list(edited or []),
            "updated_through_message_id": None,
            "created_at": _iso(self.now), "updated_at": _iso(self.now),
        }

    def _guest_details(self, request: httpx.Request, contact_id: str,
                       business: str) -> httpx.Response:
        if self.fail_guest_details:
            return httpx.Response(500, json={"detail": "boom"})
        owned = any(c["contact"]["id"] == contact_id and c["business"] == business
                    for c in self.conversations.values())
        if not owned:
            return httpx.Response(404, json={"detail": "Contact not found"})
        row = self.guest_details.get(contact_id)
        if request.method == "GET":
            if row is None:
                return httpx.Response(404, json={"detail": "No guest details yet"})
            return httpx.Response(200, json=row)
        if request.method == "DELETE":
            self.guest_details.pop(contact_id, None)
            return httpx.Response(204)
        body = json.loads(request.content)  # PATCH
        if row is None:
            self.set_guest_details(contact_id, {})
            row = self.guest_details[contact_id]
        row["data"].update(body)
        row["admin_edited_fields"] += [f for f in self.GUEST_FIELDS
                                       if f in body and f not in row["admin_edited_fields"]]
        return httpx.Response(200, json=row)

    def _summary(self, request: httpx.Request, contact_id: str, business: str) -> httpx.Response:
        if self.fail_summary:
            return httpx.Response(500, json={"detail": "boom"})
        owned = any(c["contact"]["id"] == contact_id and c["business"] == business
                    for c in self.conversations.values())
        if not owned:
            return httpx.Response(404, json={"detail": "Contact not found"})
        row = self.summaries.get(contact_id)
        if request.method == "GET":
            if row is None:
                return httpx.Response(404, json={"detail": "No summary yet"})
            return httpx.Response(200, json=row)
        if request.method == "DELETE":
            self.summaries.pop(contact_id, None)
            return httpx.Response(204)
        body = json.loads(request.content)
        if request.method == "PUT":
            edited = row["admin_edited_fields"] if row else []
            data = dict(body["data"])
            for f in edited:
                data[f] = row["data"].get(f)
            self.set_summary(contact_id, data, through=body.get("summarised_through_message_id"),
                             edited=edited)
            self.summaries[contact_id]["model"] = body.get("model")
        else:  # PATCH
            if row is None:
                self.set_summary(contact_id, {})
                row = self.summaries[contact_id]
            row["data"].update(body)
            row["admin_edited_fields"] += [f for f in self.FIELDS
                                           if f in body and f not in row["admin_edited_fields"]]
        return httpx.Response(200, json=self.summaries[contact_id])
