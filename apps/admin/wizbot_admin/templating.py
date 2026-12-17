"""Jinja2 templates for the admin pages, and the one helper every page renders through.

Purpose:
    Holds the single Jinja2Templates instance with the filters the templates use (pretty JSON
    for the webhook log, names, times and labels for Chats, prices for availability), so
    routers share one setup.

How it is used:
    Routers call render(request, "page.html", status_code, **context); the signed-in user
    (request.state.user, set by the auth guard) is always in the context as `user`, and the
    browser's theme choice (theme.theme_for) as `theme`, which base.html puts on <html>.

Contents:
    BASE_DIR: the wizbot_admin package folder (templates/ and static/ live here).
    templates: the shared Jinja2Templates instance.
    render(request, name, status_code, **context): a TemplateResponse with `user` and `theme`.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import chats
from .availability import money
from .stages import STAGE_LABELS, stage_label
from .theme import THEME_LABELS, next_theme, theme_for
from .llm_log import highlight_tags, pretty
from .webhook_log import pretty_json

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["pretty_json"] = pretty_json
templates.env.filters["highlight_tags"] = highlight_tags  # WIZ-41
templates.env.filters["pretty"] = pretty
for _name in (
    "display_name",
    "initial",
    "type_label",
    "preview",
    "status_label",
    "short_time",
    "list_time",
    "iso",
    "format_number",
    "ago",
    "nice_date",
    "age_words",
    "reply_note",
    "pause_reason",  # WIZ-77
    "needs_person",  # WIZ-77
):
    templates.env.filters[_name] = getattr(chats, _name)
templates.env.filters["stage_label"] = stage_label  # WIZ-39
templates.env.filters["money"] = money  # WIZ-49: "5,192 INR"
templates.env.globals["stage_labels"] = STAGE_LABELS
templates.env.globals["theme_labels"] = THEME_LABELS
templates.env.globals["next_theme"] = next_theme


def render(request: Request, name: str, status_code: int = 200, **context):
    """Render template `name` with the signed-in user, the theme choice and `context`."""
    base = {"user": request.state.user, "theme": theme_for(request)}
    return templates.TemplateResponse(request, name, {**base, **context}, status_code=status_code)
