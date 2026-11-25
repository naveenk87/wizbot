"""Tests for knowledge chunking (WIZ-5): normalising, sections, boundaries, sizes and overlap.

Purpose:
    Checks the chunking rules from the WIZ-5 ticket: whitespace is normalised and empty chunks
    dropped; Markdown headings make sections with their heading path; chunks break at
    paragraphs, then sentences, and mid-sentence only when nothing else fits; a paragraph
    longer than a chunk is still split, with overlap; chunks are about the configured size and
    overlap the previous one by about the configured overlap; FAQ entries and tables stay
    whole when they fit; 200,000 characters of pasted text chunk quickly.

How it is used:
    Run with `pytest` from apps/admin.

Contents:
    Helpers sentence, paragraph, overlap_tokens. Test classes per rule.
"""

import random
import time

import pytest

from wizbot_admin.ingestion.chunking import (
    Chunker,
    Section,
    normalise,
    sections_from_markdown,
)
from wizbot_admin.ingestion.embeddings import ApproxTokenizer

TOK = ApproxTokenizer()
WORDS = [
    "bread",
    "cake",
    "oven",
    "order",
    "delivery",
    "fresh",
    "sourdough",
    "flour",
    "butter",
    "shop",
]


def sentence(rng: random.Random, n: int | None = None) -> str:
    """A random sentence of `n` words ending with a full stop."""
    words = [rng.choice(WORDS) for _ in range(n or rng.randint(6, 16))]
    return " ".join(words).capitalize() + "."


def paragraph(rng: random.Random, sentences: int) -> str:
    """`sentences` random sentences."""
    return " ".join(sentence(rng) for _ in range(sentences))


def overlap_tokens(a: str, b: str) -> int:
    """Tokens of the longest start of `b` that `a` ends with (ignoring whitespace changes)."""
    a_words, b_words = a.split(), b.split()
    best = 0
    for n in range(1, min(len(a_words), len(b_words)) + 1):
        if a_words[-n:] == b_words[:n]:
            best = n
    return TOK.count(" ".join(b_words[:best]))


class TestNormalise:
    """Line endings, whitespace runs and blank lines are normalised first."""

    def test_line_endings_spaces_and_blank_runs(self):
        text = "Hello\r\n\r\n\r\n\r\nworld  \t again here\r\nend   "
        assert normalise(text) == "Hello\n\nworld again here\nend"

    def test_whitespace_only_is_empty(self):
        assert normalise(" \n\t \r\n ") == ""
        assert Chunker(TOK).chunk(sections_from_markdown(" \n\n \n")) == []


class TestSections:
    """Headings and pages become sections, and chunks keep them."""

    def test_headings_make_sections_with_their_path(self):
        text = (
            "Intro text.\n\n# Shop\n\nWe sell bread.\n\n## Hours\n\nOpen 9-5.\n\n"
            "# Delivery\n\nFree."
        )
        sections = sections_from_markdown(text)
        assert [(s.heading, s.text) for s in sections] == [
            (None, "Intro text."),
            ("Shop", "We sell bread."),
            ("Shop > Hours", "Open 9-5."),
            ("Delivery", "Free."),
        ]

    def test_heading_without_body_is_dropped(self):
        assert sections_from_markdown("# Empty\n\n# Full\n\nText.") == [Section("Text.", "Full")]

    def test_hash_without_space_is_not_a_heading(self):
        assert sections_from_markdown("#hashtag text")[0].heading is None

    def test_chunks_keep_heading_and_index(self):
        rng = random.Random(1)
        text = "# Hours\n\n" + paragraph(rng, 3) + "\n\n# Delivery\n\n" + paragraph(rng, 3)
        chunks = Chunker(TOK, 500, 75).chunk(sections_from_markdown(text))
        assert [(c.index, c.heading) for c in chunks] == [(0, "Hours"), (1, "Delivery")]

    def test_page_numbers_are_kept(self):
        chunks = Chunker(TOK).chunk([Section("Page one.", page=1), Section("Page two.", page=2)])
        assert [(c.page, c.text) for c in chunks] == [(1, "Page one."), (2, "Page two.")]


class TestBoundaries:
    """Chunks break at paragraphs, then sentences, then words."""

    def test_short_text_is_one_chunk(self):
        chunks = Chunker(TOK, 500, 75).chunk(sections_from_markdown("Para one.\n\nPara two."))
        assert [c.text for c in chunks] == ["Para one.\n\nPara two."]

    def test_breaks_at_paragraphs_when_they_fit(self):
        rng = random.Random(2)
        paragraphs = [paragraph(rng, 4) for _ in range(20)]
        chunker = Chunker(TOK, 200, 0)
        chunks = chunker.chunk(sections_from_markdown("\n\n".join(paragraphs)))
        assert len(chunks) > 3
        for chunk in chunks:
            # Without overlap every chunk is whole paragraphs.
            for part in chunk.text.split("\n\n"):
                assert part in paragraphs

    def test_long_paragraph_breaks_at_sentences_with_overlap(self):
        rng = random.Random(3)
        sentences = [sentence(rng) for _ in range(120)]
        chunker = Chunker(TOK, 200, 30)
        chunks = chunker.chunk([Section(" ".join(sentences))])
        assert len(chunks) > 3
        for chunk in chunks:
            # Each chunk ends at a sentence; it may start inside one when that is the overlap.
            assert chunk.text.endswith(".")
            assert chunk.token_count <= 200
        for a, b in zip(chunks, chunks[1:], strict=False):
            assert 15 <= overlap_tokens(a.text, b.text) <= 30

    def test_sentence_longer_than_a_chunk_breaks_at_words(self):
        rng = random.Random(4)
        long_sentence = sentence(rng, 400)
        chunks = Chunker(TOK, 100, 10).chunk([Section(long_sentence)])
        assert len(chunks) >= 4
        words = set(long_sentence.rstrip(".").lower().split())
        for chunk in chunks:
            assert chunk.token_count <= 100
            assert all(w.strip(".").lower() in words for w in chunk.text.split())

    def test_word_longer_than_a_chunk_is_cut(self):
        chunks = Chunker(TOK, 50, 5).chunk([Section("x" * 2000)])
        assert len(chunks) > 1
        assert all(c.token_count <= 50 for c in chunks)
        assert "".join(c.text for c in chunks).count("x") >= 2000

    def test_faq_entry_stays_whole(self):
        rng = random.Random(5)
        filler = [paragraph(rng, 3) for _ in range(6)]
        faq = "Do you deliver on Sundays?\n\n" + paragraph(rng, 3)
        text = "\n\n".join(filler[:3] + [faq] + filler[3:])
        chunks = Chunker(TOK, 150, 20).chunk(sections_from_markdown(text))
        holding = [c for c in chunks if "Do you deliver on Sundays?" in c.text]
        question, answer = faq.split("\n\n")
        assert any(answer in c.text for c in holding)

    def test_table_stays_whole_when_it_fits(self):
        table = "\n".join(f"| Item {i} | {i}.50 |" for i in range(12))
        rng = random.Random(6)
        text = paragraph(rng, 6) + "\n\n" + table + "\n\n" + paragraph(rng, 6)
        chunker = Chunker(TOK, 120, 20)
        assert TOK.count(table) <= 120
        chunks = chunker.chunk([Section(text)])
        assert any(table in c.text for c in chunks)


class TestSizes:
    """Chunks are about the configured size and overlap; settings are checked."""

    @pytest.mark.parametrize("size,overlap", [(500, 75), (300, 45), (120, 0)])
    def test_chunks_are_about_the_size_and_overlap(self, size, overlap):
        rng = random.Random(size)
        text = "\n\n".join(paragraph(rng, rng.randint(1, 10)) for _ in range(150))
        chunks = Chunker(TOK, size, overlap).chunk([Section(text)])
        assert len(chunks) > 5
        body = chunks[:-1]
        assert all(c.token_count <= size + 5 for c in chunks)
        # Most chunks are filled well past half the size.
        assert sum(c.token_count for c in body) / len(body) >= size * 0.7
        if overlap:
            overlaps = [
                overlap_tokens(a.text, b.text) for a, b in zip(chunks, chunks[1:], strict=False)
            ]
            assert all(o > 0 for o in overlaps)
            assert all(o <= overlap + 2 for o in overlaps)
            assert sum(overlaps) / len(overlaps) >= overlap * 0.5
        else:
            assert all(
                overlap_tokens(a.text, b.text) == 0
                for a, b in zip(chunks, chunks[1:], strict=False)
            )

    def test_max_length_pasted_text_chunks_quickly(self):
        rng = random.Random(7)
        text = ""
        while len(text) < 200_000:
            text += paragraph(rng, rng.randint(2, 8)) + "\n\n"
        text = text[:200_000]
        started = time.perf_counter()
        chunks = Chunker(TOK, 500, 75).chunk(sections_from_markdown(text))
        assert time.perf_counter() - started < 5
        assert len(chunks) > 50
        assert [c.index for c in chunks] == list(range(len(chunks)))

    def test_bad_settings_are_refused(self):
        with pytest.raises(ValueError):
            Chunker(TOK, 10, 0)
        with pytest.raises(ValueError):
            Chunker(TOK, 100, 60)

    def test_embed_text_adds_title_and_heading(self):
        chunk = Chunker(TOK).chunk([Section("Body.", heading="Hours")])[0]
        assert chunk.embed_text("Shop info") == "Shop info > Hours\n\nBody."
        assert Chunker(TOK).chunk([Section("Body.")])[0].embed_text() == "Body."
