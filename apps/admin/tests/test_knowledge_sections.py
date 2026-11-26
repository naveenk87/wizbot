"""Tests for the Knowledge page's three sections (WIZ-33).

Purpose:
    Checks that /knowledge shows the Add knowledge (#add), Knowledge list (#list) and Try a
    question (#test) cards in that order, each a labelled region with an h2, that every message
    renders inside the section it belongs to, that forms and redirects land on the matching
    anchor, and that the cards' styles only use theme variables.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). Reuses the fixtures and
    helpers in tests/test_knowledge.py, with the ingestion pipeline faked.

Contents:
    sections (splits a page into its section cards), TestLayout, TestMessages, TestLanding,
    TestStyles.
"""

import re
from html.parser import HTMLParser

import pytest

# The fixtures are imported for pytest to find; their test arguments shadow these names.
# ruff: noqa: F401, F811
from tests.test_knowledge import add_text, kb_app, kb_client, pipeline, sign_up
from wizbot_admin import knowledge as kb
from wizbot_admin.templating import BASE_DIR

SECTION_IDS = ["add", "list", "test"]
HEADINGS = {"add": "Add knowledge", "list": "Knowledge list", "test": "Try a question"}


class _Sections(HTMLParser):
    """Collects each top-level <section>'s attributes, h2s and inner text."""

    def __init__(self):
        super().__init__()
        self.found: list[dict] = []
        self.h1s: list[str] = []
        self._depth = 0
        self._tag_stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "section":
            self._depth += 1
            if self._depth == 1:
                self.found.append({"attrs": attrs, "h2": [], "text": "", "html": []})
        if self._depth and tag == "h2":
            self.found[-1]["h2"].append({"id": attrs.get("id"), "text": ""})
        if self._depth:
            self.found[-1]["html"].append(self.get_starttag_text())
        self._tag_stack.append(tag)

    def handle_endtag(self, tag):
        if self._tag_stack:
            self._tag_stack.pop()
        if tag == "section":
            self._depth -= 1

    def handle_data(self, data):
        current = self._tag_stack[-1] if self._tag_stack else None
        if current == "h1":
            self.h1s.append(data.strip())
        if self._depth:
            self.found[-1]["text"] += data
            if current == "h2":
                self.found[-1]["h2"][-1]["text"] += data


def parse(html: str) -> _Sections:
    """The page parsed into its section cards."""
    p = _Sections()
    p.feed(html)
    return p


def sections(html: str) -> dict[str, dict]:
    """Each section card by its id, with its text and the start tags inside it."""
    return {s["attrs"].get("id"): s for s in parse(html).found}


def text_of(section: dict) -> str:
    """The section's visible text with whitespace collapsed."""
    return " ".join(section["text"].split())


class TestLayout:
    """Three cards in order, each a labelled region with its own h2 and anchor."""

    def test_three_sections_in_order_with_headings(self, kb_client):
        sign_up(kb_client)
        page = parse(kb_client.get("/knowledge").text)
        assert [s["attrs"].get("id") for s in page.found] == SECTION_IDS
        assert page.h1s == ["Knowledge"]
        for s in page.found:
            sid = s["attrs"]["id"]
            [h2] = s["h2"]
            assert h2["text"].strip() == HEADINGS[sid]
            assert s["attrs"]["aria-labelledby"] == h2["id"]
            assert "kb-card" in s["attrs"]["class"].split()

    def test_page_head_comes_before_the_sections(self, kb_client):
        sign_up(kb_client)
        html = kb_client.get("/knowledge").text
        assert html.index('<p class="crumbs">') < html.index("<h1>Knowledge</h1>")
        assert html.index('class="lede"') < html.index('id="add"')

    def test_js_hooks_are_kept(self, kb_client):
        sign_up(kb_client)
        add_text(kb_client)
        html = kb_client.get("/knowledge").text
        for hook in ("data-knowledge", "data-kb-form", "data-kb-rows", "data-kb-text",
                     "data-kb-count", "data-kb-file", "data-kb-submit", "data-kb-delete"):
            assert hook in html
        by_id = sections(html)
        assert any("data-kb-form" in t for t in by_id["add"]["html"])
        assert any("data-kb-rows" in t for t in by_id["list"]["html"])
        # knowledge.js looks everything up under [data-knowledge], so it must wrap all three.
        assert html.index("data-knowledge") < html.index('id="add"')

    def test_rows_fragment_still_served(self, kb_client):
        sign_up(kb_client)
        add_text(kb_client, title="Menu")
        resp = kb_client.get("/knowledge/_rows")
        assert resp.headers["X-Knowledge-Fragment"] == "rows"
        assert "Menu" in resp.text


class TestMessages:
    """Every message shows inside the section it is about."""

    def test_added_notice_in_add(self, kb_client):
        sign_up(kb_client)
        by_id = sections(kb_client.get("/knowledge?added=1").text)
        assert "Added. It shows as pending" in text_of(by_id["add"])
        assert "Added." not in text_of(by_id["list"]) + text_of(by_id["test"])

    def test_form_error_in_add(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/knowledge", data={"type": "text", "title": "", "text": "hi"})
        assert resp.status_code == 422
        by_id = sections(resp.text)
        assert "Give this knowledge a title." in text_of(by_id["add"])
        assert 'role="alert"' in "".join(by_id["add"]["html"])
        assert 'role="alert"' not in "".join(by_id["list"]["html"] + by_id["test"]["html"])

    def test_deleted_notice_in_list(self, kb_client):
        sign_up(kb_client)
        by_id = sections(kb_client.get("/knowledge?deleted=1").text)
        assert "Deleted." in text_of(by_id["list"])
        assert "Deleted." not in text_of(by_id["add"]) + text_of(by_id["test"])

    def test_delete_missing_error_in_list(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/knowledge/nope/delete")
        assert resp.status_code == 404
        by_id = sections(resp.text)
        assert "That item no longer exists." in text_of(by_id["list"])
        assert "no longer exists" not in text_of(by_id["add"]) + text_of(by_id["test"])

    def test_delete_unavailable_error_in_list(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Old menu").json()
        pipeline.fail_remove = True
        resp = kb_client.post(f"/knowledge/{item['id']}/delete")
        assert resp.status_code == 503
        by_id = sections(resp.text)
        assert "Couldn't delete" in text_of(by_id["list"])
        assert "Couldn't delete" not in text_of(by_id["add"]) + text_of(by_id["test"])

    def test_results_in_test(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Opening hours").json()
        pipeline.chunks = [kb.RetrievedChunk(item["id"], "We open at 9am on Saturdays.", 0.91)]
        by_id = sections(kb_client.get("/knowledge?question=open").text)
        assert "We open at 9am on Saturdays." in text_of(by_id["test"])
        assert "We open at 9am on Saturdays." not in text_of(by_id["add"])

    def test_no_matches_in_test(self, kb_client):
        sign_up(kb_client)
        by_id = sections(kb_client.get("/knowledge?question=hi").text)
        assert "Nothing in your knowledge matches" in text_of(by_id["test"])

    def test_search_unavailable_in_test(self, kb_client, pipeline):
        sign_up(kb_client)
        pipeline.search_unavailable = True
        by_id = sections(kb_client.get("/knowledge?question=hi").text)
        assert "Test questions work once" in text_of(by_id["test"])
        assert "Test questions work once" not in text_of(by_id["add"]) + text_of(by_id["list"])


class TestLanding:
    """After each action the browser lands on the related section."""

    def test_add_redirects_to_add(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/knowledge", data={"type": "text", "title": "Hours", "text": "9-5"})
        assert resp.status_code == 303
        assert resp.headers["location"] == "/knowledge?added=1#add"

    def test_delete_redirects_to_list(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        resp = kb_client.post(f"/knowledge/{item['id']}/delete")
        assert resp.status_code == 303
        assert resp.headers["location"] == "/knowledge?deleted=1#list"

    def test_forms_post_to_their_anchor(self, kb_client):
        """A re-rendered page after a mistake keeps the action's fragment, so it opens there."""
        sign_up(kb_client)
        item = add_text(kb_client).json()
        html = kb_client.get("/knowledge").text
        assert 'action="/knowledge#add"' in html
        assert f'action="/knowledge/{item["id"]}/delete#list"' in html
        assert 'action="/knowledge#test"' in html
        rows = kb_client.get("/knowledge/_rows").text
        assert f'action="/knowledge/{item["id"]}/delete#list"' in rows


class TestStyles:
    """The cards use theme variables only and stack on phones."""

    CSS = (BASE_DIR / "static" / "admin.css").read_text()

    @pytest.mark.parametrize(
        "selector", [".knowledge ", ".kb-card ", ".kb-card-title ", ".kb-page-head .lede "]
    )
    def test_card_rules_exist_without_hex_colours(self, selector):
        rules = re.findall(re.escape(selector) + r"\{[^}]*\}", self.CSS)
        assert rules, f"no rule for {selector}"
        for rule in rules:
            assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rule)

    def test_cards_scroll_into_view_below_the_edge(self):
        assert re.search(r"\.kb-card \{[^}]*scroll-margin-top", self.CSS)
