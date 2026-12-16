"""The admin app's routes, one APIRouter per feature.

Purpose:
    Keeps each page's handlers in its own module so main.py only wires them together. Routers
    read shared objects (settings, the messaging API client, the webhook log reader, the rate
    limiters) from request.app.state rather than closures.

How it is used:
    main.create_app includes every router in ROUTERS, in order.

Contents:
    ROUTERS: dashboard, auth pages, chats, guest details (WIZ-75), webhook log, LLM call log (WIZ-41), knowledge, ask,
    availability (WIZ-47), internal (WIZ-40), auth JSON API, theme fallback.
    ask, auth, availability, dashboard, chats, guest_details, internal, knowledge, llm_log,
    theme, webhook_log: the feature modules.
"""

from __future__ import annotations

from . import (
    ask,
    auth,
    availability,
    chats,
    dashboard,
    guest_details,
    internal,
    knowledge,
    llm_log,
    theme,
    webhook_log,
)

# Order matches the routes' order before WIZ-30 (only /chats paths overlap, inside one router).
ROUTERS = (
    dashboard.health_router,
    auth.pages_router,
    dashboard.router,
    chats.router,
    guest_details.router,  # WIZ-75: the Chats panel's Guest details actions
    webhook_log.router,
    llm_log.router,  # WIZ-41
    knowledge.router,  # WIZ-6
    ask.router,  # WIZ-34
    availability.router,  # WIZ-47
    internal.router,  # WIZ-40: services/api's auto-reply calls, bearer key, no session
    auth.api_router,
    theme.router,
)
