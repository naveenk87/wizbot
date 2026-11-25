"""The admin's colour theme choice (WIZ-31): System, Light or Dark, kept in a cookie.

Purpose:
    One place for the theme cookie's name, its allowed values and how a request's choice is
    read, so the page layout, the POST /theme fallback and static/theme.js agree.

How it is used:
    templating.render puts theme_for(request) in every page's context as `theme`, and
    templates/base.html renders it as <html data-theme="...">, so the first paint already has
    the chosen theme. routers/theme.py sets the cookie when JavaScript is off.

Contents:
    THEME_COOKIE, THEME_MAX_AGE: the cookie's name and lifetime (one year).
    THEMES: the allowed values, in the order the toggle cycles through them.
    THEME_LABELS: the name of each value shown to people.
    theme_for(request): the request's choice; unknown or missing values mean "system".
    next_theme(theme): the value the toggle switches to after `theme`.
"""

from __future__ import annotations

from fastapi import Request

THEME_COOKIE = "wizbot_theme"
THEME_MAX_AGE = 365 * 24 * 3600
THEMES = ("system", "light", "dark")
THEME_LABELS = {"system": "System", "light": "Light", "dark": "Dark"}


def theme_for(request: Request) -> str:
    """The theme chosen in this browser, or "system" when none (or an unknown one) is set."""
    value = request.cookies.get(THEME_COOKIE, "")
    return value if value in THEMES else "system"


def next_theme(theme: str) -> str:
    """The theme after `theme` in the toggle's System → Light → Dark cycle."""
    index = THEMES.index(theme) if theme in THEMES else 0
    return THEMES[(index + 1) % len(THEMES)]
