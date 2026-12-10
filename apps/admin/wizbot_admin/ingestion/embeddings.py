"""Embedding providers and tokenizers for knowledge ingestion (WIZ-5).

Purpose:
    Keeps the embedding model behind a small interface so it can be swapped. An Embedder turns
    chunk texts and questions into vectors and brings the tokenizer that chunk sizes are
    measured with. Four providers are built in:
    - "fastembed" (WIZ-62, the default): an ONNX model run inside this process by fastembed,
      on CPU, with no model server. The default registry uses nomic-ai/nomic-embed-text-v1.5-Q
      (768 dimensions); the Docker image bakes the model in, so it needs no download at run time.
    - "ollama" (WIZ-32): a model served by an Ollama you run yourself, called through
      LangChain's OllamaEmbeddings. Neither compose nor AWS runs Ollama any more (WIZ-62).
    - "openai": any OpenAI-compatible POST {base}/embeddings endpoint (OpenAI, Azure OpenAI
      behind a gateway, LiteLLM). Default model text-embedding-3-small, 1536 dimensions, tokens
      counted with tiktoken.
    - "hashing": a local, offline embedder that hashes words and word pairs into a vector. It
      needs no key and is deterministic, which suits development and tests, but its search
      quality is far below a real model, so use it only where search quality doesn't matter.
    PrefixedEmbedder adds the task prefixes some models expect (nomic-embed-text wants
    "search_document: " before chunks and "search_query: " before questions).

How it is used:
    The model registry (wizbot_admin.ai) builds the embedder for a task from its config;
    ingestion.build_pipeline asks it for get_embedder("knowledge"). The pipeline calls
    embed_documents() for chunks, embed_query() for questions, and passes .tokenizer to the
    Chunker. Tests use HashingEmbedder, OpenAIEmbedder and OllamaEmbedder on an
    httpx.MockTransport, or FastEmbedEmbedder with a fake model factory.

Contents:
    EmbeddingError: the provider failed or returned something unusable.
    Tokenizer: count(text) and split(text, max_tokens).
    ApproxTokenizer: a regex tokenizer (about one token per short word piece or punctuation).
    TiktokenTokenizer: the OpenAI tokenizer; make_tokenizer() falls back to ApproxTokenizer.
    Embedder: the interface (name, dimensions, tokenizer, embed_documents, embed_query).
    HashingEmbedder, OpenAIEmbedder, OllamaEmbedder, FastEmbedEmbedder: the built-in providers.
    PrefixedEmbedder: wraps an embedder to prefix document and query texts.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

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


class OllamaEmbedder:
    """A model served by Ollama, through LangChain's OllamaEmbeddings (POST /api/embed)."""

    def __init__(
        self,
        model: str = "nomic-embed-text:latest",
        dimensions: int = 768,
        base_url: str = "http://localhost:11434",
        *,
        timeout: float = 120.0,
        batch_size: int = 32,
        num_ctx: int | None = None,
        transport: httpx.BaseTransport | None = None,
        tokenizer: Tokenizer | None = None,
    ):
        """`dimensions` is checked against every vector Ollama returns."""
        from langchain_ollama import OllamaEmbeddings

        self.name = model
        self.dimensions = dimensions
        self.tokenizer = tokenizer or ApproxTokenizer()
        self._batch_size = batch_size
        client_kwargs: dict = {"timeout": timeout}
        if transport is not None:
            client_kwargs["transport"] = transport
        self.langchain = OllamaEmbeddings(
            model=model, base_url=base_url, num_ctx=num_ctx, client_kwargs=client_kwargs
        )

    def _embed(self, texts: list[str]) -> list[list[float]]:
        import ollama

        try:
            vectors = self.langchain.embed_documents(texts)
        except ollama.ResponseError as exc:
            raise EmbeddingError(
                f"Ollama returned {exc.status_code} for {self.name}: {exc.error}"
            ) from exc
        except (ConnectionError, httpx.HTTPError) as exc:
            raise EmbeddingError(f"Ollama request failed: {exc}") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise EmbeddingError("Ollama returned an unexpected response") from exc
        if len(vectors) != len(texts) or any(len(v) != self.dimensions for v in vectors):
            raise EmbeddingError(
                f"expected {len(texts)} vectors of {self.dimensions} dimensions from {self.name}"
            )
        return [[float(x) for x in v] for v in vectors]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Vectors for `texts`, `batch_size` per request."""
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch_size):
            out.extend(self._embed(texts[i : i + self._batch_size]))
        return out

    def embed_query(self, text: str) -> list[float]:
        """The vector for one question."""
        return self._embed([text])[0]

    def close(self) -> None:
        """Close LangChain's HTTP client."""
        client = getattr(self.langchain, "_client", None)
        close = getattr(client, "close", None)
        if callable(close):
            close()


class FastEmbedEmbedder:
    """An ONNX embedding model run in this process by fastembed (WIZ-62): no model server.

    The model loads on first use, from `cache_dir` (else FASTEMBED_CACHE_PATH, which the Docker
    image sets to the folder it baked the model into). fastembed downloads a missing model from
    Hugging Face, so outside the image the first call needs network access.
    """

    def __init__(
        self,
        model: str = "nomic-ai/nomic-embed-text-v1.5-Q",
        dimensions: int = 768,
        *,
        cache_dir: str | None = None,
        threads: int | None = None,
        batch_size: int = 32,
        tokenizer: Tokenizer | None = None,
        factory: Callable[..., Any] | None = None,
    ):
        """`dimensions` is checked against every vector. `factory` replaces fastembed's
        TextEmbedding(model_name=, cache_dir=, threads=) in tests."""
        self.name = model
        self.dimensions = dimensions
        self.tokenizer = tokenizer or ApproxTokenizer()
        self._cache_dir = cache_dir or os.environ.get("FASTEMBED_CACHE_PATH") or None
        self._threads = threads
        self._batch_size = batch_size
        self._factory = factory
        self._model: Any = None
        self._lock = threading.Lock()

    def _load(self) -> Any:
        with self._lock:
            if self._model is None:
                factory = self._factory
                if factory is None:
                    from fastembed import TextEmbedding

                    factory = TextEmbedding
                started = time.monotonic()
                try:
                    self._model = factory(
                        model_name=self.name, cache_dir=self._cache_dir, threads=self._threads
                    )
                except Exception as exc:  # fastembed raises ValueError, OSError, ONNX errors
                    raise EmbeddingError(
                        f"couldn't load embedding model {self.name}: {exc}"
                    ) from exc
                log.info(
                    "embedding model loaded",
                    extra={"model": self.name, "seconds": round(time.monotonic() - started, 2)},
                )
            return self._model

    def _embed(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        try:
            vectors = [
                [float(x) for x in v] for v in model.embed(texts, batch_size=self._batch_size)
            ]
        except Exception as exc:
            raise EmbeddingError(f"embedding model {self.name} failed: {exc}") from exc
        if len(vectors) != len(texts) or any(len(v) != self.dimensions for v in vectors):
            raise EmbeddingError(
                f"expected {len(texts)} vectors of {self.dimensions} dimensions from {self.name}"
            )
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Vectors for `texts`."""
        return self._embed(texts) if texts else []

    def embed_query(self, text: str) -> list[float]:
        """The vector for one question."""
        return self._embed([text])[0]


class PrefixedEmbedder:
    """Adds task prefixes to the texts another embedder sees (same name, dimensions, tokenizer)."""

    def __init__(self, inner: Embedder, document_prefix: str = "", query_prefix: str = ""):
        """Chunks get `document_prefix`, questions get `query_prefix`."""
        self.inner = inner
        self.name = inner.name
        self.dimensions = inner.dimensions
        self.tokenizer = inner.tokenizer
        self.document_prefix = document_prefix
        self.query_prefix = query_prefix

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """The inner embedder's vectors for the prefixed chunk texts."""
        return self.inner.embed_documents([self.document_prefix + t for t in texts])

    def embed_query(self, text: str) -> list[float]:
        """The inner embedder's vector for the prefixed question."""
        return self.inner.embed_query(self.query_prefix + text)

    def close(self) -> None:
        """Close the inner embedder if it holds a client."""
        close = getattr(self.inner, "close", None)
        if callable(close):
            close()
