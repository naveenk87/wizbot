"""Tests for the admin's dark and light mode (WIZ-31).

Purpose:
    Checks that the wizbot_theme cookie decides <html data-theme> on every page (unknown
    values mean System), that POST /theme saves the choice and only redirects to local paths,
    that /theme works without a session, and that admin.css keeps each themed colour in the
    theme variable blocks only.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin).

Contents:
    TestRenderedTheme, TestThemeFallback, TestThemeStylesheet, and
    test_pick_dark_then_reload_shows_dark (the user-level scenario for acceptance criterion 2).
"""

import re

import pytest

from wizbot_admin.middleware import is_public
from wizbot_admin.templating import BASE_DIR
from wizbot_admin.theme import THEME_COOKIE, next_theme

CSS = (BASE_DIR / "static" / "admin.css").read_text()


def html_theme(response) -> str:
    """The data-theme value on the page's <html> element."""
    match = re.search(r'<html lang="en" data-theme="([^"]*)">', response.text)
    assert match, "page has no <html data-theme>"
    return match.group(1)


def theme_colour_metas(response) -> list[str]:
    """The page's <meta name="theme-color"> tags."""
    return re.findall(r'<meta name="theme-color"[^>]*>', response.text)


class TestRenderedTheme:
    """The server renders the cookie's theme on <html> so the first paint is right."""

    def test_no_cookie_follows_the_system(self, client):
        page = client.get("/login")
        assert html_theme(page) == "system"
        metas = theme_colour_metas(page)
        assert len(metas) == 2
        assert 'content="#008069" media="(prefers-color-scheme: light)"' in metas[0]
        assert 'content="#0b141a" media="(prefers-color-scheme: dark)"' in metas[1]

    @pytest.mark.parametrize(("value", "colour"), [("light", "#008069"), ("dark", "#0b141a")])
    def test_cookie_forces_the_theme(self, client, value, colour):
        client.cookies.set(THEME_COOKIE, value)
        page = client.get("/login")
        assert html_theme(page) == value
        assert theme_colour_metas(page) == [f'<meta name="theme-color" content="{colour}">']

    @pytest.mark.parametrize("value", ["blue", "DARK", "", '"><script>'])
    def test_unknown_value_falls_back_to_system(self, client, value):
        client.cookies.set(THEME_COOKIE, value)
        page = client.get("/signup")
        assert html_theme(page) == "system"
        assert "<script>" not in page.text.split("</head>")[0].replace(
            '<script src="/static/theme.js" defer></script>', ""
        )

    def test_toggle_on_login_and_signup_without_a_session(self, client):
        for path in ("/login", "/signup"):
            page = client.get(path)
            assert 'action="/theme"' in page.text
            assert 'aria-label="Theme: System. Switch to Light"' in page.text

    def test_toggle_names_the_current_choice_and_offers_the_next(self, client):
        client.cookies.set(THEME_COOKIE, "dark")
        page = client.get("/login?next=/chats")
        assert 'aria-label="Theme: Dark. Switch to System"' in page.text
        assert '<input type="hidden" name="theme" value="system">' in page.text
        assert '<input type="hidden" name="next" value="/login?next=/chats">' in page.text

    def test_signed_in_pages_carry_the_theme(self, client, signup):
        assert signup().status_code == 201
        client.cookies.set(THEME_COOKIE, "dark")
        for path in ("/", "/webhook-log", "/chats"):
            page = client.get(path)  # webhook log is 403 and chats 503 here; both still render
            assert page.status_code in (200, 403, 503), path
            assert html_theme(page) == "dark"
            assert 'action="/theme"' in page.text

    def test_cycle_order(self):
        assert [next_theme(t) for t in ("system", "light", "dark", "bogus")] == [
            "light",
            "dark",
            "system",
            "light",
        ]


class TestThemeFallback:
    """POST /theme: the no-JavaScript path of the toggle."""

    def test_is_public(self, client):
        assert is_public("/theme")
        response = client.post("/theme", data={"theme": "dark", "next": "/login"})
        assert response.status_code == 303

    @pytest.mark.parametrize("value", ["system", "light", "dark"])
    def test_sets_the_cookie_and_returns_to_the_page(self, client, value):
        response = client.post("/theme", data={"theme": value, "next": "/webhook-log?page=2"})
        assert response.status_code == 303
        assert response.headers["location"] == "/webhook-log?page=2"
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{THEME_COOKIE}={value};")
        assert "Max-Age=31536000" in cookie
        assert "Path=/" in cookie
        assert "SameSite=lax" in cookie
        assert "HttpOnly" not in cookie

    def test_unknown_value_saves_system(self, client):
        response = client.post("/theme", data={"theme": "neon", "next": "/"})
        assert response.headers["set-cookie"].startswith(f"{THEME_COOKIE}=system;")

    @pytest.mark.parametrize(
        "target",
        ["https://evil.example/", "//evil.example/", "/\\evil.example", "javascript:x", ""],
    )
    def test_rejects_off_site_redirects(self, client, target):
        response = client.post("/theme", data={"theme": "dark", "next": target})
        assert response.status_code == 303
        assert response.headers["location"] == "/"

    def test_cross_site_post_is_blocked(self, client):
        response = client.post(
            "/theme", data={"theme": "dark"}, headers={"origin": "https://evil.example"}
        )
        assert response.status_code == 403


def test_pick_dark_then_reload_shows_dark(client, signup):
    """Pick Dark, reload, see Dark; it stays after logging out and in, and System goes back."""
    assert signup().status_code == 201
    assert html_theme(client.get("/")) == "system"

    response = client.post("/theme", data={"theme": "dark", "next": "/"})
    assert response.headers["location"] == "/"
    assert html_theme(client.get("/")) == "dark"  # the reload

    client.post("/logout")
    assert html_theme(client.get("/login")) == "dark"

    client.post("/theme", data={"theme": "system", "next": "/login"})
    assert html_theme(client.get("/login")) == "system"


class TestThemeStylesheet:
    """admin.css keeps each themed colour in the theme blocks (acceptance criterion 7)."""

    def _dark_blocks(self):
        media = re.search(
            r'@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme="light"\]\) \{'
            r"(.*?)\}\s*\}",
            CSS,
            re.S,
        )
        forced = re.search(r':root\[data-theme="dark"\] \{(.*?)\}', CSS, re.S)
        assert media and forced
        return media.group(1), forced.group(1)

    def test_prefers_color_scheme_only_in_the_theme_block(self):
        assert CSS.count("prefers-color-scheme") == 1

    def test_both_dark_blocks_are_identical(self):
        media, forced = self._dark_blocks()
        normalise = lambda block: [line.strip() for line in block.strip().splitlines()]  # noqa: E731
        assert normalise(media) == normalise(forced)

    def test_no_hex_colours_outside_the_theme_blocks(self):
        rules = CSS[CSS.index("* { box-sizing") :]
        assert re.findall(r"#[0-9a-fA-F]{3,8}\b", rules) == []
