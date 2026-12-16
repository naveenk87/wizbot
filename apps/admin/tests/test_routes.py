"""Route-list test for the admin app (WIZ-30).

Purpose:
    Pins every path, method and handler name the app serves, as they were before main.py was
    split into routers, so a refactor cannot drop, rename or reorder a route by accident.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). When a ticket adds or
    changes a route on purpose, update EXPECTED_ROUTES in the same change.

Contents:
    EXPECTED_ROUTES: (path, methods, name) in registration order, captured from main before WIZ-30,
    plus routes added on purpose since (the Knowledge page, WIZ-6; POST /theme, WIZ-31; the Ask page, WIZ-34;
    the Chats Stage form, WIZ-39; the Chats summary actions, WIZ-38; the auto-reply switch,
    pause and internal endpoints, WIZ-40; the LLM call log, WIZ-41; Resend on an LLM call, WIZ-66).
    test_route_list_unchanged, test_chats_static_paths_match_before_conversation_id,
    test_main_has_no_route_handlers.
"""

import inspect

from wizbot_admin import main

EXPECTED_ROUTES = [
    ("/static", (), "static"),
    ("/health", ("GET",), "health"),
    ("/login", ("GET",), "login_page"),
    ("/login", ("POST",), "login_submit"),
    ("/signup", ("GET",), "signup_page"),
    ("/signup", ("POST",), "signup_submit"),
    ("/logout", ("POST",), "logout_submit"),
    ("/", ("GET",), "dashboard"),
    ("/chats", ("GET",), "chats_page"),
    ("/chats/_rows", ("GET",), "chats_rows"),
    ("/chats/media/{media_id}", ("GET",), "chats_media"),
    ("/chats/auto-replies", ("POST",), "chats_auto_replies_submit"),  # WIZ-40
    ("/chats/greeting", ("POST",), "chats_greeting_submit"),  # WIZ-42
    ("/chats/{conversation_id}", ("GET",), "chat_page"),
    ("/chats/{conversation_id}/_older", ("GET",), "chat_older"),
    ("/chats/{conversation_id}/auto-reply", ("POST",), "chat_auto_reply_submit"),  # WIZ-40
    ("/chats/{conversation_id}/ai-history", ("POST",), "chat_ai_history_submit"),  # WIZ-43
    ("/chats/{conversation_id}/stage", ("POST",), "chat_stage_submit"),  # WIZ-39
    ("/chats/{conversation_id}/summary/refresh", ("POST",), "chat_summary_refresh"),  # WIZ-38
    ("/chats/{conversation_id}/summary", ("POST",), "chat_summary_edit"),
    ("/chats/{conversation_id}/summary/clear", ("POST",), "chat_summary_clear"),
    ("/chats/{conversation_id}/guest-details", ("POST",), "chat_guest_details_edit"),  # WIZ-75
    ("/chats/{conversation_id}/guest-details/clear", ("POST",), "chat_guest_details_clear"),
    ("/webhook-log", ("GET",), "webhook_log_page"),
    ("/webhook-log/{event_id}", ("GET",), "webhook_event_page"),
    ("/api/webhook-events", ("GET",), "api_webhook_events"),
    ("/api/webhook-events/{event_id}", ("GET",), "api_webhook_event"),
    ("/llm-log", ("GET",), "llm_log_page"),  # WIZ-41
    ("/llm-log/{call_id}", ("GET",), "llm_call_page"),
    ("/llm-log/{call_id}/resend", ("POST",), "llm_call_resend"),  # WIZ-66
    ("/api/llm-calls", ("GET",), "api_llm_calls"),
    ("/api/llm-calls/{call_id}", ("GET",), "api_llm_call"),
    ("/api/llm-calls/{call_id}/resend", ("POST",), "api_llm_call_resend"),  # WIZ-66
    ("/knowledge", ("GET",), "knowledge_page"),  # WIZ-6
    ("/knowledge", ("POST",), "knowledge_add"),
    ("/knowledge/_rows", ("GET",), "knowledge_rows"),
    ("/knowledge/{item_id}", ("GET",), "knowledge_item"),  # WIZ-61
    ("/knowledge/{item_id}", ("POST",), "knowledge_item_save"),
    ("/knowledge/{item_id}/delete", ("POST",), "knowledge_delete"),
    ("/api/knowledge", ("GET",), "api_knowledge_list"),
    ("/api/knowledge", ("POST",), "api_knowledge_create"),
    ("/api/knowledge/search", ("POST",), "api_knowledge_search"),
    ("/api/knowledge/{item_id}", ("GET",), "api_knowledge_get"),
    ("/api/knowledge/{item_id}", ("PATCH",), "api_knowledge_update"),  # WIZ-61
    ("/api/knowledge/{item_id}", ("DELETE",), "api_knowledge_delete"),
    ("/ask", ("GET",), "ask_page"),  # WIZ-34
    ("/ask", ("POST",), "ask_submit"),
    ("/ask/{question_id}/rating", ("POST",), "ask_rating"),
    ("/api/ask", ("POST",), "api_ask"),
    ("/availability", ("GET",), "availability_page"),  # WIZ-47
    ("/availability/refresh", ("POST",), "availability_refresh"),
    ("/internal/replies", ("POST",), "internal_reply"),  # WIZ-40
    (
        "/internal/contacts/{contact_id}/summary/refresh",
        ("POST",),
        "internal_summary_refresh",
    ),
    ("/api/auth/signup", ("POST",), "api_signup"),
    ("/api/auth/login", ("POST",), "api_login"),
    ("/api/auth/logout", ("POST",), "api_logout"),
    ("/api/me", ("GET",), "api_me"),
    ("/theme", ("POST",), "theme_submit"),  # WIZ-31
]


def _flatten(routes):
    """(path, methods, name) for every route, in matching order.

    FastAPI 0.165+ keeps an included router as one branch in app.routes (with the router's
    own routes under `original_router`); older versions copy the routes in flat. Our routers
    have no prefix, so walking the branches gives the same list either way.
    """
    out = []
    for r in routes:
        if hasattr(r, "original_router"):
            out.extend(_flatten(r.original_router.routes))
        else:
            out.append((r.path, tuple(sorted(getattr(r, "methods", None) or ())), r.name))
    return out


def test_route_list_unchanged(app):
    """Every path, method and handler name, in order, matches EXPECTED_ROUTES."""
    assert _flatten(app.routes) == EXPECTED_ROUTES


def test_chats_static_paths_match_before_conversation_id(app):
    """/chats/_rows and /chats/media/... must be tried before /chats/{conversation_id}."""
    paths = [path for path, _, _ in _flatten(app.routes)]
    dynamic = paths.index("/chats/{conversation_id}")
    assert paths.index("/chats/_rows") < dynamic
    assert paths.index("/chats/media/{media_id}") < dynamic


def test_main_has_no_route_handlers():
    """main.py only wires the app together (WIZ-30 acceptance criterion 1)."""
    source = inspect.getsource(main)
    for decorator in ("@app.get", "@app.post", "@app.put", "@app.delete", "@router."):
        assert decorator not in source
    assert len(source.splitlines()) <= 120
