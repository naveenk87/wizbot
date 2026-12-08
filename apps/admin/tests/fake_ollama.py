"""A fake Ollama server on an httpx.MockTransport, for the model registry tests (WIZ-32).

Purpose:
    Lets the tests run the real LangChain clients (OllamaEmbeddings, ChatOllama) without an
    Ollama install. It answers POST /api/embed with hashing-embedder vectors (so similar texts
    get similar vectors and search works) and POST /api/chat with a canned reply streamed as
    NDJSON, and records every request so tests can check models, prefixes and options.

How it is used:
    fake = FakeOllama(); registry = load_registry(settings, transport=fake.transport).
    Set fake.fail_status, fake.connect_error, fake.timeout or fake.dimensions to make it fail.

Contents:
    FakeOllama: the fake server (transport, embed_requests, chat_requests, reply).
"""

from __future__ import annotations

import json

import httpx

from wizbot_admin.ingestion.embeddings import HashingEmbedder

PREFIXES = ("search_document: ", "search_query: ")


class FakeOllama:
    """Serves /api/embed and /api/chat; records requests; can fail on demand."""

    def __init__(self, dimensions: int = 768, reply: str = "We open at 7am."):
        """`dimensions` is the vector length /api/embed returns."""
        self.dimensions = dimensions
        self.reply = reply
        self.done_reason = "stop"  # "length" when num_predict cut the reply off (WIZ-55)
        self.embed_requests: list[dict] = []
        self.chat_requests: list[dict] = []
        self.fail_status: int | None = None
        self.connect_error = False
        self.timeout = False
        self.transport = httpx.MockTransport(self._handle)

    @property
    def embedded_texts(self) -> list[str]:
        """Every text sent to /api/embed, as sent (with prefixes)."""
        return [t for r in self.embed_requests for t in r["input"]]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.connect_error:
            raise httpx.ConnectError("connection refused", request=request)
        if self.timeout:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.fail_status:
            return httpx.Response(self.fail_status, json={"error": "model not found"})
        body = json.loads(request.content)
        if request.url.path == "/api/embed":
            self.embed_requests.append(body)
            hashing = HashingEmbedder(self.dimensions)
            texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
            plain = [_strip(t) for t in texts]
            return httpx.Response(
                200, json={"model": body["model"], "embeddings": hashing.embed_documents(plain)}
            )
        if request.url.path == "/api/chat":
            self.chat_requests.append(body)
            half = len(self.reply) // 2
            lines = [
                {"message": {"role": "assistant", "content": self.reply[:half]}, "done": False},
                {
                    "message": {"role": "assistant", "content": self.reply[half:]},
                    "done": True,
                    "done_reason": self.done_reason,
                    # Token counts, as Ollama reports them (WIZ-41 records these).
                    "prompt_eval_count": 42,
                    "eval_count": 7,
                },
            ]
            for line in lines:
                line.update(model=body["model"], created_at="2026-11-25T00:00:00Z")
            content = "\n".join(json.dumps(line) for line in lines).encode()
            return httpx.Response(
                200, content=content, headers={"content-type": "application/x-ndjson"}
            )
        return httpx.Response(404, json={"error": "not found"})


def _strip(text: str) -> str:
    for prefix in PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text
