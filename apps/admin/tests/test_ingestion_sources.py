"""Tests for knowledge sources (WIZ-5): SSRF-guarded URL fetching, extraction, embeddings.

Purpose:
    Checks that URL fetching refuses private, loopback, link-local, metadata and other
    internal addresses (including through redirects, IPv6 forms and mixed DNS answers),
    connects to the address it checked, and enforces size, type and redirect limits; that
    PDF (by page), DOCX (by heading, with tables), HTML (by heading, without scripts and
    navigation) and TXT extract the right text; and that the OpenAI-compatible embedder
    batches, retries and validates responses.

How it is used:
    Run with `pytest` from apps/admin. DNS and HTTP are faked; nothing leaves the machine.

Contents:
    TestAddressCheck, TestFetch, TestExtract, TestEmbeddings.
"""

import httpx
import pytest

from tests.ingestion_helpers import fake_resolver, make_docx, make_pdf, pages_transport
from wizbot_admin.ingestion.embeddings import (
    ApproxTokenizer,
    EmbeddingError,
    HashingEmbedder,
    OpenAIEmbedder,
)
from wizbot_admin.ingestion.extract import (
    ExtractError,
    extract_docx,
    extract_fetched,
    extract_file,
    extract_html,
    extract_pdf,
)
from wizbot_admin.ingestion.fetch import Fetched, FetchError, UrlFetcher, is_public_address

PUBLIC = "93.184.215.14"
HTML = b"<html><head><title>Acme</title><style>p{}</style></head><body><p>Fresh bread</p></body>"


def fetcher(dns=None, pages=None, **kwargs):
    """A UrlFetcher on fake DNS and canned pages."""
    return UrlFetcher(
        resolver=fake_resolver(dns or {"acme.example": [PUBLIC]}),
        transport=pages_transport(pages or {}),
        **kwargs,
    )


class TestAddressCheck:
    """Only globally routable addresses may be fetched."""

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.1.2.3",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",  # cloud metadata
            "100.64.0.1",  # carrier-grade NAT
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fe80::1",
            "fc00::1",
            "::ffff:127.0.0.1",  # IPv4-mapped
            "::ffff:169.254.169.254",
            "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
            "2002:7f00:1::",  # 6to4 of 127.0.0.1
            "fd00:ec2::254",  # AWS IPv6 metadata
            "not-an-ip",
        ],
    )
    def test_internal_addresses_are_refused(self, address):
        assert not is_public_address(address)

    @pytest.mark.parametrize("address", [PUBLIC, "8.8.8.8", "2606:4700:4700::1111"])
    def test_public_addresses_are_allowed(self, address):
        assert is_public_address(address)


class TestFetch:
    """URL fetching guards: schemes, ports, DNS answers, redirects, size and type."""

    def test_fetches_through_the_checked_ip_with_host_and_sni(self):
        f = fetcher(
            pages={f"https://{PUBLIC}/menu?x=1": (200, {"content-type": "text/html"}, HTML)}
        )
        result = f.fetch("https://acme.example/menu?x=1#top")
        assert result.body == HTML and result.content_type == "text/html"
        sent = f._transport.seen[0]
        assert sent.headers["host"] == "acme.example"
        assert sent.extensions["sni_hostname"] == "acme.example"

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:10.0.0.1]/",
            "http://internal.example/",
            "http://mixed.example/",
            "http://localhost.example/",
        ],
    )
    def test_internal_hosts_are_refused_before_connecting(self, url):
        dns = {
            "internal.example": ["10.0.0.5"],
            "mixed.example": [PUBLIC, "192.168.0.10"],  # any internal answer refuses the host
            "localhost.example": ["127.0.0.1"],
        }
        f = fetcher(dns=dns)
        with pytest.raises(FetchError, match="private or internal"):
            f.fetch(url)
        assert f._transport.seen == []

    @pytest.mark.parametrize(
        "url,message",
        [
            ("ftp://acme.example/", "Only http"),
            ("file:///etc/passwd", "Only http"),
            ("http://user:pw@acme.example/", "user name"),
            ("http://acme.example:8080/", "standard port"),
            ("https://acme.example:22/", "standard port"),
            ("http://nowhere.example/", "Couldn't find"),
        ],
    )
    def test_bad_urls_are_refused(self, url, message):
        with pytest.raises(FetchError, match=message):
            fetcher().fetch(url)

    def test_redirect_to_internal_address_is_refused(self):
        pages = {
            f"http://{PUBLIC}/go": (302, {"location": "http://169.254.169.254/latest/"}, b""),
        }
        f = fetcher(pages=pages)
        with pytest.raises(FetchError, match="private or internal"):
            f.fetch("http://acme.example/go")
        assert len(f._transport.seen) == 1

    def test_redirects_are_followed_and_checked(self):
        pages = {
            f"http://{PUBLIC}/old": (301, {"location": "https://acme.example/new"}, b""),
            f"https://{PUBLIC}/new": (200, {"content-type": "text/html; charset=utf-8"}, HTML),
        }
        result = fetcher(pages=pages).fetch("http://acme.example/old")
        assert result.url == "https://acme.example/new"
        assert result.charset == "utf-8"

    def test_redirect_loop_stops(self):
        pages = {f"http://{PUBLIC}/loop": (302, {"location": "/loop"}, b"")}
        with pytest.raises(FetchError, match="too many"):
            fetcher(pages=pages).fetch("http://acme.example/loop")

    def test_large_body_is_refused(self):
        pages = {f"http://{PUBLIC}/": (200, {"content-type": "text/plain"}, b"a" * 2048)}
        with pytest.raises(FetchError, match="larger than"):
            fetcher(pages=pages, max_bytes=1024).fetch("http://acme.example/")

    def test_unreadable_type_and_errors_are_refused(self):
        pages = {
            f"http://{PUBLIC}/img": (200, {"content-type": "image/png"}, b"\x89PNG"),
            f"http://{PUBLIC}/gone": (410, {"content-type": "text/html"}, b""),
        }
        with pytest.raises(FetchError, match="image/png"):
            fetcher(pages=pages).fetch("http://acme.example/img")
        with pytest.raises(FetchError, match="410"):
            fetcher(pages=pages).fetch("http://acme.example/gone")

    def test_proxy_environment_is_ignored(self, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
        pages = {f"https://{PUBLIC}/": (200, {"content-type": "text/html"}, HTML)}
        assert fetcher(pages=pages).fetch("https://acme.example/").body == HTML


class TestExtract:
    """Text extraction from PDF, DOCX, HTML and TXT."""

    def test_pdf_page_by_page(self):
        sections = extract_pdf(make_pdf(["We bake sourdough daily.", "", "Delivery is free."]))
        assert [(s.page, s.text) for s in sections] == [
            (1, "We bake sourdough daily."),
            (3, "Delivery is free."),
        ]

    def test_broken_pdf_has_a_clear_error(self):
        with pytest.raises(ExtractError, match="couldn't be read"):
            extract_pdf(b"%PDF-1.7\nnot really")

    def test_docx_by_heading_with_tables(self):
        sections = extract_docx(make_docx())
        # The Title style and Heading 1 are both top-level headings.
        assert [s.heading for s in sections] == [
            "Acme Bakery handbook",
            "Opening hours",
            "Opening hours > Prices",
        ]
        assert "9am on Saturdays" in sections[1].text
        assert sections[2].text == "| Sourdough | 4.50 |\n| Croissant | 2.20 |"

    def test_html_by_heading_without_boilerplate(self):
        html = """<html><head><title>Acme Bakery</title><script>var x = "secret";</script></head>
        <body><nav><a href="/">Home</a> <a href="/menu">Menu</a></nav>
        <p>Intro &amp; welcome.</p>
        <h1>Opening hours</h1><p>Mon&ndash;Fri 7am.</p><ul><li>Sat 9am</li><li>Sun closed</li></ul>
        <h2>Prices</h2><table><tr><th>Item</th><th>Price</th></tr><tr><td>Loaf</td><td>4</td></tr></table>
        <footer>Copyright</footer></body></html>"""
        sections = extract_html(html)
        assert [(s.heading, s.text) for s in sections] == [
            ("Acme Bakery", "Intro & welcome."),
            ("Opening hours", "Mon–Fri 7am.\n\n- Sat 9am\n- Sun closed"),
            ("Opening hours > Prices", "| Item | Price |\n| Loaf | 4 |"),
        ]
        joined = " ".join(s.text for s in sections)
        assert "secret" not in joined and "Home" not in joined and "Copyright" not in joined

    def test_files_by_type(self):
        assert extract_file(b"\xef\xbb\xbf# Hi\n\nText", "a.txt", "text/plain")[0].heading == "Hi"
        assert extract_file(make_pdf(["P"]), "a.pdf", "application/pdf")[0].page == 1
        with pytest.raises(ExtractError):
            extract_file(b"x", "a.exe", "application/octet-stream")

    def test_fetched_by_content_type(self):
        page = Fetched(
            "https://a.example/",
            "text/html",
            "latin-1",
            "<h1>Caf\xe9</h1><p>Hi</p>".encode("latin-1"),
        )
        assert extract_fetched(page)[0].heading == "Café"
        pdf = Fetched("https://a.example/x.pdf", "application/pdf", None, make_pdf(["Menu"]))
        assert extract_fetched(pdf)[0].text == "Menu"

    def test_docx_zip_bomb_is_refused(self, monkeypatch):
        from wizbot_admin.ingestion import extract

        monkeypatch.setattr(extract, "MAX_UNZIPPED_BYTES", 1000)
        with pytest.raises(ExtractError, match="too large"):
            extract_docx(make_docx())


def openai_transport(responses):
    """Serve the given (status, json) responses in order; records request bodies."""
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        bodies.append(json.loads(request.content))
        status, payload = responses.pop(0)
        return httpx.Response(status, json=payload)

    t = httpx.MockTransport(handler)
    t.bodies = bodies
    return t


def vectors(n, dims=3):
    """An /embeddings response with `n` vectors, given out of order."""
    return {"data": [{"index": i, "embedding": [float(i)] * dims} for i in reversed(range(n))]}


class TestEmbeddings:
    """The OpenAI-compatible and hashing embedders."""

    def make(self, responses, **kwargs):
        transport = openai_transport(responses)
        e = OpenAIEmbedder(
            "key", dimensions=3, transport=transport, tokenizer=ApproxTokenizer(), **kwargs
        )
        return e, transport

    def test_batches_and_orders(self, monkeypatch):
        e, t = self.make([(200, vectors(2)), (200, vectors(1))], batch_size=2)
        out = e.embed_documents(["a", "b", "c"])
        assert out == [[0.0] * 3, [1.0] * 3, [0.0] * 3]
        assert [b["input"] for b in t.bodies] == [["a", "b"], ["c"]]
        assert t.bodies[0]["model"] == "text-embedding-3-small" and t.bodies[0]["dimensions"] == 3

    def test_retries_rate_limits(self, monkeypatch):
        monkeypatch.setattr("wizbot_admin.ingestion.embeddings.time.sleep", lambda s: None)
        e, _ = self.make([(429, {}), (503, {}), (200, vectors(1))])
        assert e.embed_query("q") == [0.0] * 3

    def test_errors_and_bad_responses(self, monkeypatch):
        monkeypatch.setattr("wizbot_admin.ingestion.embeddings.time.sleep", lambda s: None)
        e, _ = self.make([(401, {"error": "bad key"})])
        with pytest.raises(EmbeddingError, match="401"):
            e.embed_query("q")
        e, _ = self.make([(200, {"data": [{"index": 0, "embedding": [1.0]}]})])
        with pytest.raises(EmbeddingError, match="dimensions"):
            e.embed_query("q")
        e, _ = self.make([(500, {})] * 3)
        with pytest.raises(EmbeddingError, match="500"):
            e.embed_query("q")

    def test_hashing_embedder_is_deterministic_and_similar_for_similar_text(self):
        e = HashingEmbedder(256)
        a, b, c = e.embed_documents(["fresh sourdough bread", "sourdough bread fresh", "tax law"])
        assert a == e.embed_query("fresh sourdough bread")
        dot = lambda x, y: sum(i * j for i, j in zip(x, y, strict=True))  # noqa: E731
        assert dot(a, b) > dot(a, c)
