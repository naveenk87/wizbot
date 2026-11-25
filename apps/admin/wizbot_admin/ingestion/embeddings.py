"""Embedding providers and tokenizers for knowledge ingestion (WIZ-5).

Purpose:
    Keeps the embedding model behind a small interface so it can be swapped. An Embedder turns
    chunk texts and questions into vectors and brings the tokenizer that chunk sizes are
    measured with. Two providers are built in:
    - "openai": any OpenAI-compatible POST {base}/embeddings endpoint (OpenAI, Azure OpenAI
      behind a gateway, a local server such as Ollama or LiteLLM). Default model
      text-embedding-3-small, 1536 dimensions, tokens counted with tiktoken.
    - "hashing": a local, offline embedder that hashes words and word pairs into a vector. It
      needs no key and is deterministic, which suits development and tests, but its search
      quality is far below a real model, so it is never chosen outside development unless
      EMBEDDING_PROVIDER=hashing is set.

How it is used:
    ingestion.build_pipeline calls make_embedder(settings). The pipeline calls
    embed_documents() for chunks, embed_query() for questions, and passes .tokenizer to the
    Chunker. Tests use HashingEmbedder, or OpenAIEmbedder on an httpx.MockTransport.

Contents:
    EmbeddingError: the provider failed or returned something unusable.
    Tokenizer: count(text) and split(text, max_tokens).
    ApproxTokenizer: a regex tokenizer (about one token per short word piece or punctuation).
    TiktokenTokenizer: the OpenAI tokenizer; make_tokenizer() falls back to ApproxTokenizer.
    Embedder: the interface (name, dimensions, tokenizer, embed_documents, embed_query).
    HashingEmbedder, OpenAIEmbedder: the built-in providers.
    make_embedder(settings): the provider the settings ask for, or None when none is set.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Protocol

import httpx

if TYPE_CHECKING:
    from ..config import Settings

log = logging.getLogger("wizbot_admin.ingestion")


class EmbeddingError(RuntimeError):
    """The embedding provider failed, timed out or returned something unusable."""


class Tokenizer(Protocol):
    """Counts tokens the way the embedding model does, and cuts text into token runs."""

    def count(self, text: str) -> int:
        """Tokens in `text`."""

    def split(self, text: str, max_tokens: int) -> list[str]:
        """`text` cut into consecutive pieces of at most `max_tokens` tokens."""


class ApproxTokenizer:
    """Word pieces of up to 4 letters or digits, and each punctuation mark, as one token.

    That lands close to real BPE tokenizers for English prose (about 1.3 tokens per word),
    and needs no download.
    """

    _TOKEN = re.compile(r"\w{1,4}|[^\w\s]")

    def count(self, text: str) -> int:
        """Approximate tokens in `text`."""
        return len(self._TOKEN.findall(text))

    def split(self, text: str, max_tokens: int) -> list[str]:
        """Cut at token boundaries every `max_tokens` tokens."""
        spans = [m.start() for m in self._TOKEN.finditer(text)]
        cuts = spans[max_tokens::max_tokens]
        pieces, start = [], 0
        for cut in cuts:
            pieces.append(text[start:cut])
            start = cut
        pieces.append(text[start:])
        return [p.strip() for p in pieces if p.strip()]


class TiktokenTokenizer:
    """OpenAI's tokenizer (tiktoken), e.g. cl100k_base for the text-embedding-3 models."""

    def __init__(self, model: str):
        """Load the encoding for `model` (tiktoken may download it once and cache it)."""
        import tiktoken

        try:
            self._enc = tiktoken.encoding_for_model(model)
        except KeyError:
            self._enc = tiktoken.get_encoding("cl100k_base")

    def count(self, text: str) -> int:
        """Exact tokens in `text`."""
        return len(self._enc.encode(text, disallowed_special=()))

    def split(self, text: str, max_tokens: int) -> list[str]:
        """Cut every `max_tokens` tokens."""
        ids = self._enc.encode(text, disallowed_special=())
        pieces = (self._enc.decode(ids[i : i + max_tokens]) for i in range(0, len(ids), max_tokens))
        return [p.strip() for p in pieces if p.strip()]


def make_tokenizer(model: str) -> Tokenizer:
    """tiktoken for `model` if it can be loaded, else ApproxTokenizer (logged)."""
    try:
        return TiktokenTokenizer(model)
    except Exception as exc:  # noqa: BLE001 - missing package or no network for the download
        log.warning("tiktoken unavailable (%s); chunk sizes use an approximate tokenizer", exc)
        return ApproxTokenizer()


class Embedder(Protocol):
    """Turns texts into vectors of `dimensions` floats; similar meaning, similar vectors."""

    name: str
    dimensions: int
    tokenizer: Tokenizer

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """One vector per chunk text, in order."""

    def embed_query(self, text: str) -> list[float]:
        """The vector for a question."""


def _l2(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


class HashingEmbedder:
    """Offline embedder: hashed word and word-pair counts, L2-normalised (development, tests)."""

    _WORD = re.compile(r"\w+")

    def __init__(self, dimensions: int = 384):
        """`dimensions` buckets; collisions get rarer as it grows."""
        self.name = f"hashing-{dimensions}"
        self.dimensions = dimensions
        self.tokenizer: Tokenizer = ApproxTokenizer()

    def _bucket(self, feature: str) -> tuple[int, float]:
        digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        return value % self.dimensions, (1.0 if value >> 63 else -1.0)

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        words = [w.lower() for w in self._WORD.findall(text)]
        features = words + [f"{a} {b}" for a, b in zip(words, words[1:], strict=False)]
        for feature in features:
            index, sign = self._bucket(feature)
            vector[index] += sign
        return _l2(vector)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """One hashed vector per text."""
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        """The hashed vector for a question."""
        return self._embed(text)


class OpenAIEmbedder:
    """Calls an OpenAI-compatible /embeddings endpoint in batches, retrying 429 and 5xx."""

    def __init__(
        self,
        api_key: str,
        model: str = "text-embedding-3-small",
        dimensions: int = 1536,
        base_url: str = "https://api.openai.com/v1",
        *,
        batch_size: int = 64,
        timeout: float = 30.0,
        retries: int = 2,
        transport: httpx.BaseTransport | None = None,
        tokenizer: Tokenizer | None = None,
        send_dimensions: bool = True,
    ):
        """`send_dimensions` passes `dimensions` to the API (text-embedding-3 models accept it)."""
        self.name = model
        self.dimensions = dimensions
        self.tokenizer = tokenizer or make_tokenizer(model)
        self._model = model
        self._batch_size = batch_size
        self._retries = retries
        self._send_dimensions = send_dimensions
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()

    def _post(self, batch: list[str]) -> list[list[float]]:
        body: dict = {"model": self._model, "input": batch, "encoding_format": "float"}
        if self._send_dimensions:
            body["dimensions"] = self.dimensions
        for attempt in range(self._retries + 1):
            try:
                resp = self._client.post("/embeddings", json=body)
            except httpx.HTTPError as exc:
                if attempt == self._retries:
                    raise EmbeddingError(f"embedding request failed: {exc}") from exc
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    if attempt == self._retries:
                        raise EmbeddingError(f"embedding provider returned {resp.status_code}")
                elif resp.status_code != 200:
                    raise EmbeddingError(f"embedding provider returned {resp.status_code}")
                else:
                    return self._parse(resp, len(batch))
            time.sleep(min(2.0**attempt, 8.0))
        raise EmbeddingError("embedding request failed")  # pragma: no cover - loop returns

    def _parse(self, resp: httpx.Response, expected: int) -> list[list[float]]:
        try:
            data = sorted(resp.json()["data"], key=lambda d: d["index"])
            vectors = [[float(v) for v in d["embedding"]] for d in data]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError("embedding provider returned an unexpected response") from exc
        if len(vectors) != expected or any(len(v) != self.dimensions for v in vectors):
            raise EmbeddingError(
                f"expected {expected} vectors of {self.dimensions} dimensions from {self._model}"
            )
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Vectors for `texts`, `batch_size` per request."""
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch_size):
            out.extend(self._post(texts[i : i + self._batch_size]))
        return out

    def embed_query(self, text: str) -> list[float]:
        """The vector for one question."""
        return self._post([text])[0]


def make_embedder(settings: Settings) -> Embedder | None:
    """The provider EMBEDDING_PROVIDER names. Empty: hashing in development, else None."""
    provider = settings.embedding_provider.strip().lower()
    if not provider:
        if settings.app_env != "development":
            return None
        provider = "hashing"
    if provider == "hashing":
        return HashingEmbedder(settings.embedding_dimensions or 384)
    if provider == "openai":
        if not settings.embedding_api_key and "api.openai.com" in settings.embedding_api_base_url:
            raise RuntimeError("EMBEDDING_API_KEY is required for EMBEDDING_PROVIDER=openai")
        return OpenAIEmbedder(
            settings.embedding_api_key,
            model=settings.embedding_model,
            dimensions=settings.embedding_dimensions or 1536,
            base_url=settings.embedding_api_base_url,
            send_dimensions=settings.embedding_send_dimensions,
        )
    raise RuntimeError(f"unknown EMBEDDING_PROVIDER {settings.embedding_provider!r}")
