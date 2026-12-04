"""A fake WhatsApp Graph API for media downloads and sends, served through httpx.MockTransport.

Purpose:
    Lets the media tests run the real GraphMediaClient and MediaDownloader, and the send tests
    (WIZ-12) the real GraphSendClient and SendService, without the network, including the
    failures that drive retries.

How it is used:
    graph = FakeGraph(); graph.add_media("123", b"bytes", mime_type="image/jpeg"), then build a
    GraphMediaClient on graph.http_client() (or patch app.main.make_http_client to return it).
    fail_lookup() / fail_download() queue HTTP statuses or exceptions served before the real
    responses. POST /{phone_number_id}/messages answers with wamid.SENT<n>; fail_send() queues
    statuses, (status, Meta error) pairs or exceptions first; `sends` keeps each sent JSON body.
    Every request is kept in `requests`.

Contents:
    GRAPH_BASE_URL, API_VERSION, TOKEN: the values the fake expects.
    FakeGraph: the fake; handle() is the MockTransport handler, calls_to(host) counts requests.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

import httpx

GRAPH_BASE_URL = "https://graph.test"
API_VERSION = "v21.0"
TOKEN = "test-access-token"


@dataclass
class FakeGraph:
    """The fake Graph API: media by ID, queued failures, and every request it received."""

    media: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    lookup_failures: list[int | Exception] = field(default_factory=list)
    download_failures: list[int | Exception] = field(default_factory=list)
    reported_sha256: dict[str, str] = field(default_factory=dict)
    send_failures: list[int | tuple[int, dict] | Exception] = field(default_factory=list)
    sends: list[dict] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def add_media(self, media_id: str, content: bytes, *, mime_type: str = "image/jpeg") -> None:
        self.media[media_id] = (content, mime_type)

    def fail_lookup(self, *failures: int | Exception) -> None:
        self.lookup_failures.extend(failures)

    def fail_download(self, *failures: int | Exception) -> None:
        self.download_failures.extend(failures)

    def fail_send(self, *failures: int | tuple[int, dict] | Exception) -> None:
        self.send_failures.extend(failures)

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"message": "Invalid OAuth access token"}})
        if request.url.host == "graph.test" and request.url.path.endswith("/messages"):
            return self._send(request)
        if request.url.host == "graph.test":
            return self._lookup(request)
        if request.url.host == "lookaside.test":
            return self._download(request)
        return httpx.Response(404)

    def _lookup(self, request: httpx.Request) -> httpx.Response:
        if self.lookup_failures:
            return _failure(self.lookup_failures.pop(0), request)
        media_id = request.url.path.rsplit("/", 1)[-1]
        if media_id not in self.media:
            return httpx.Response(404, json={"error": {"message": "Unsupported get request"}})
        content, mime_type = self.media[media_id]
        return httpx.Response(
            200,
            json={
                "messaging_product": "whatsapp",
                "url": f"https://lookaside.test/whatsapp_business/attachments/?mid={media_id}",
                "mime_type": mime_type,
                "sha256": self.reported_sha256.get(media_id, hashlib.sha256(content).hexdigest()),
                "file_size": len(content),
                "id": media_id,
            },
        )

    def _download(self, request: httpx.Request) -> httpx.Response:
        if self.download_failures:
            return _failure(self.download_failures.pop(0), request)
        content, mime_type = self.media[request.url.params["mid"]]
        return httpx.Response(200, content=content, headers={"Content-Type": mime_type})

    def _send(self, request: httpx.Request) -> httpx.Response:
        if self.send_failures:
            failure = self.send_failures.pop(0)
            if isinstance(failure, tuple):
                status, error = failure
                return httpx.Response(status, json={"error": error}, request=request)
            return _failure(failure, request)
        body = json.loads(request.content)
        self.sends.append(body)
        return httpx.Response(
            200,
            json={
                "messaging_product": "whatsapp",
                "contacts": [{"input": body["to"], "wa_id": body["to"]}],
                "messages": [{"id": f"wamid.SENT{len(self.sends)}"}],
            },
        )

    def send_calls(self) -> int:
        return sum(1 for r in self.requests if r.url.path.endswith("/messages"))

    def calls_to(self, host: str) -> int:
        return sum(1 for r in self.requests if r.url.host == host)


def _failure(failure: int | Exception, request: httpx.Request) -> httpx.Response:
    if isinstance(failure, Exception):
        raise failure
    return httpx.Response(failure, request=request)
