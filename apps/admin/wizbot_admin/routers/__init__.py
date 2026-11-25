"""The admin app's routes, one APIRouter per feature.

Purpose:
    Keeps each page's handlers in its own module so main.py only wires them together. Routers
    read shared objects (settings, the messaging API client, the webhook log reader, the rate
    limiters) from request.app.state rather than closures.

How it is used:
    main.create_app includes every router in ROUTERS, in order.

Contents:
    ROUTERS: dashboard, auth pages, chats, webhook log, auth JSON API, theme fallback.
    auth, dashboard, chats, theme, webhook_log: the feature modules.
"""

from __future__ import annotations

from . import auth, chats, dashboard, theme, webhook_log

# Order matches the routes' order before WIZ-30 (only /chats paths overlap, inside one router).
ROUTERS = (
    dashboard.health_router,
    auth.pages_router,
    dashboard.router,
    chats.router,
    webhook_log.router,
    auth.api_router,
    theme.router,
)
