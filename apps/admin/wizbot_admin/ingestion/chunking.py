"""Splitting knowledge text into overlapping, token-sized chunks (WIZ-5).

Purpose:
    Turns the text of a knowledge item into chunks the embedding model can index. Text is first
    normalised (line endings, runs of spaces), then cut into sections (Markdown-style `#`
    headings, or one section per PDF page), and each section is split recursively: at
    paragraphs (blank lines) first, then lines, then sentences, then words, and mid-word only
    when nothing else fits. Pieces are packed into chunks of about `chunk_tokens` tokens, and
    each chunk starts with the last `overlap_tokens` or so of the one before it, cut at a
    sentence or word boundary. A question paragraph followed by its answer (an FAQ entry) and a
    table (consecutive `|` lines) are kept together when they fit in one chunk.

How it is used:
    ingestion.pipeline.IngestionPipeline calls Chunker(tokenizer, chunk_tokens,
    overlap_tokens).chunk(sections), with sections from ingestion.extract or
    sections_from_markdown(text) for pasted text and TXT files.

Contents:
    Section: a heading or page and its text, before chunking.
    Chunk: one chunk: index, text, heading, page, token count, and embed_text() for the model.
    normalise(text): line endings, whitespace runs and blank-line runs.
    sections_from_markdown(text): sections at `#` heading lines, each with its heading path.
    Chunker: the recursive splitter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .embeddings import Tokenizer

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_SPACES = re.compile(r"[ \t\f\v\u00a0\u2000-\u200a\u202f\u205f\u3000]+")
_BLANK_RUN = re.compile(r"\n{3,}")
# A sentence ends at . ! ? (or the CJK full stop), optionally followed by closing quotes or
# brackets, then whitespace.
_SENTENCE_END = re.compile(r"(?<=[.!?。…])\s+|(?<=[.!?。…][\"')\]”’])\s+")
_WORD = re.compile(r"\S+\s*")


@dataclass(frozen=True)
class Section:
    """A part of a document with its own heading (e.g. "Delivery > Fees") or page number."""

    text: str
    heading: str | None = None
    page: int | None = None


@dataclass(frozen=True)
class Chunk:
    """One chunk of an item, numbered from 0 across the whole item."""

    index: int
    text: str
    heading: str | None
    page: int | None
    token_count: int

    def embed_text(self, title: str | None = None) -> str:
        """The text sent to the embedding model: item title and heading give it context."""
        lead = " > ".join(p for p in (title, self.heading) if p)
        return f"{lead}\n\n{self.text}" if lead else self.text


def normalise(text: str) -> str:
    """\\n line endings, single spaces inside lines, no trailing spaces, at most one blank line."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_RUN.sub("\n\n", "\n".join(lines)).strip()


def sections_from_markdown(text: str, page: int | None = None) -> list[Section]:
    """Cut text at Markdown `#` heading lines. Each section's heading is its heading path."""
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    body: list[str] = []

    def flush() -> None:
        content = normalise("\n".join(body))
        if content:
            heading = " > ".join(title for _, title in stack) or None
            sections.append(Section(content, heading, page))
        body.clear()

    for line in normalise(text).split("\n"):
        match = _HEADING.match(line)
        if match:
            flush()
            level, title = len(match.group(1)), match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
        else:
            body.append(line)
    flush()
    return sections


def _is_table(paragraph: str) -> bool:
    return all(line.lstrip().startswith("|") for line in paragraph.split("\n"))


def _paragraphs(text: str) -> list[tuple[str, bool]]:
    """(paragraph, keep whole) pairs at blank lines. An FAQ question is joined to the answer
    after it; FAQ entries and tables are kept whole when they fit in a chunk."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    out: list[tuple[str, bool]] = []
    i = 0
    while i < len(paragraphs):
        p = paragraphs[i]
        is_question = p.endswith("?") or re.match(r"(?i)^q[:.)]\s", p) is not None
        if is_question and "\n" not in p and i + 1 < len(paragraphs):
            out.append((f"{p}\n{paragraphs[i + 1]}", True))
            i += 2
            continue
        out.append((p, _is_table(p)))
        i += 1
    return out


class Chunker:
    """Recursive splitter: paragraphs, then lines, sentences, words, then raw tokens."""

    def __init__(self, tokenizer: Tokenizer, chunk_tokens: int = 500, overlap_tokens: int = 75):
        """`overlap_tokens` must be smaller than `chunk_tokens`."""
        if chunk_tokens < 20:
            raise ValueError("chunk size must be at least 20 tokens")
        if not 0 <= overlap_tokens < chunk_tokens // 2 + 1:
            raise ValueError("overlap must be at least 0 and at most half the chunk size")
        self.tokenizer = tokenizer
        self.size = chunk_tokens
        self.overlap = overlap_tokens
        # Pieces leave room for the overlap, so every chunk can start with one.
        self.piece_max = chunk_tokens - overlap_tokens

    def count(self, text: str) -> int:
        """Tokens in `text`, by the embedding model's tokenizer."""
        return self.tokenizer.count(text)

    def chunk(self, sections: list[Section]) -> list[Chunk]:
        """Chunks for every section in order, numbered from 0; empty chunks are dropped."""
        chunks: list[Chunk] = []
        for section in sections:
            for text in self._split_section(normalise(section.text)):
                text = text.strip()
                if text:
                    chunks.append(
                        Chunk(len(chunks), text, section.heading, section.page, self.count(text))
                    )
        return chunks

    # Splitting into pieces that each fit in one chunk.

    def _pieces(self, text: str) -> list[tuple[str, str]]:
        """(separator before it, piece) pairs; every piece fits in one chunk."""
        out: list[tuple[str, str]] = []
        for paragraph, keep_whole in _paragraphs(text):
            sep = "\n\n"
            n = self.count(paragraph)
            if n <= self.piece_max or (keep_whole and n <= self.size):
                out.append((sep, paragraph))
                continue
            # A table or list too big for one chunk splits by row or line before anything else.
            for line in paragraph.split("\n") if "\n" in paragraph else [paragraph]:
                for piece in self._split_long(line):
                    out.append((sep, piece))
                    sep = " "
                sep = "\n"
        return out

    def _split_long(self, text: str) -> list[str]:
        """A line that may be too long: sentences, then words, then raw tokens."""
        limit = self.piece_max
        if self.count(text) <= limit:
            return [text]
        out: list[str] = []
        for sentence in (s for s in _SENTENCE_END.split(text) if s.strip()):
            if self.count(sentence) <= limit:
                out.append(sentence.strip())
                continue
            # Pack the sentence's words; a single word longer than a chunk is cut by tokens.
            # Counts are summed per word (close enough, and linear for very long text).
            current, used = "", 0
            for word in _WORD.findall(sentence):
                n = self.count(word)
                if n > limit:
                    if current.strip():
                        out.append(current.strip())
                    current, used = "", 0
                    out.extend(self.tokenizer.split(word.strip(), limit))
                elif used + n > limit:
                    out.append(current.strip())
                    current, used = word, n
                else:
                    current, used = current + word, used + n
            if current.strip():
                out.append(current.strip())
        return out

    # Packing pieces into chunks with overlap.

    def _split_section(self, text: str) -> list[str]:
        if not text:
            return []
        if self.count(text) <= self.size:
            return [text]
        chunks: list[str] = []
        current, used = "", 0  # the chunk being filled and its tokens (summed per piece)
        only_overlap = False  # `current` is just the overlap carried from the last chunk
        for sep, piece in self._pieces(text):
            n = self.count(piece) + (1 if current else 0)
            if used + n <= self.size:
                current = f"{current}{sep}{piece}" if current else piece
                used, only_overlap = used + n, False
                continue
            if current and not only_overlap:
                chunks.append(current)
                current = self._tail(current, self.overlap)
                used = self.count(current)
            # Shrink the overlap if the next piece wouldn't fit beside it.
            room = self.size - n
            if current and used > room:
                current = self._tail(current, room)
                used = self.count(current)
            current = f"{current}{sep}{piece}" if current else piece
            used, only_overlap = used + n, False
        if current and not only_overlap:
            chunks.append(current)
        return chunks

    def _tail(self, text: str, budget: int) -> str:
        """The end of `text` within `budget` tokens, from a sentence start, else a word start."""
        if budget <= 0:
            return ""
        sentences = [s for s in _SENTENCE_END.split(text) if s.strip()]
        tail = ""
        for sentence in reversed(sentences):
            candidate = f"{sentence.strip()} {tail}".strip()
            if self.count(candidate) > budget:
                break
            tail = candidate
        # Use whole sentences when they give at least half the overlap; else cut at words.
        if tail and self.count(tail) * 2 >= budget:
            return tail
        words = text.split()
        tail = ""
        for word in reversed(words):
            candidate = f"{word} {tail}".strip()
            if self.count(candidate) > budget:
                break
            tail = candidate
        return tail
