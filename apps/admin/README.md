# Admin interface

The backend admin interface (WIZ-1), where a business signs up, signs in, connects WhatsApp and manages its knowledge base. This first version (WIZ-2) covers accounts and authentication.

## Stack

- **Python 3.12+ with FastAPI**, matching the messaging API in `services/api/`.
- **Server-rendered pages** with Jinja2 templates and one stylesheet (`wizbot_admin/static/admin.css`). No JavaScript build step. The look follows the WhatsApp Business web style (teal-green header band, light grey canvas, white panels, green pill buttons, light and dark themes) with WizBot's own speech-bubble mark, not any WhatsApp logo.
- **SQLAlchemy 2** on **Postgres** (SQLite works for local development and tests).
- **Argon2id** password hashing (`argon2-cffi`).
- **Server-side sessions**: the browser gets a random token in an `HttpOnly`, `SameSite=Lax` cookie (and `Secure` outside development). Only an HMAC of the token is stored, so logging out deletes the session row and the old cookie stops working.

## What's here

| Route | What it does |
| --- | --- |
| `GET /login`, `POST /login` | Sign-in page and form |
| `GET /signup`, `POST /signup` | Sign-up page and form. Creates the business (tenant) and its owner, then signs in |
| `POST /logout` | Ends the session and redirects to `/login` |
| `GET /` | Dashboard (signed in only) |
| `POST /api/auth/signup` | JSON sign-up, returns `201` with the user and business |
| `POST /api/auth/login` | JSON log-in |
| `POST /api/auth/logout` | JSON log-out, returns `204` |
| `GET /api/me` | The signed-in user and their business |
| `GET /chats` | Chats (WIZ-27): every WhatsApp user, newest activity first, with search (`q`) |
| `GET /chats/{conversation_id}` | One user's chat: users list, their messages and their contact info |
| `GET /chats/_rows`, `GET /chats/{id}/_older` | HTML fragments the page loads on scroll (more users, older messages) |
| `GET /chats/media/{media_id}` | Opens a message's image, audio, video or document |
| `GET /webhook-log` | Webhook log: every call WhatsApp made to the API's webhook (WIZ-24) |
| `GET /webhook-log/{id}` | One call: response, signature, processing result, formatted and exact body |
| `GET /api/webhook-events` | JSON list, newest first. Filters: `from`, `to` (dates, UTC, inclusive), `type`, `signature`, `status_code`, `q` (wamid or number, partial), `page`, `page_size` (max 200) |
| `GET /api/webhook-events/{id}` | One call in full, including `raw_body` and `body` |
| `GET /health` | Health check |

### Code layout

`wizbot_admin/main.py` only builds the app (WIZ-30): it sets `app.state` (settings, the messaging API client, the database engine and session factory, the webhook log reader and the rate limiters), adds the auth guard, mounts `static/` and includes the routers. Each feature has its own router, and handlers read shared objects from `request.app.state`.

| Module | What's in it |
| --- | --- |
| `routers/auth.py` | `/login`, `/signup`, `/logout` pages and `/api/auth/*`, `/api/me` |
| `routers/dashboard.py` | `/` and `/health` |
| `routers/chats.py` | Every `/chats` route. `/chats/_rows` and `/chats/media/{id}` stay above `/chats/{conversation_id}` so they match first |
| `routers/webhook_log.py` | `/webhook-log` pages and `/api/webhook-events` |
| `routers/__init__.py` | `ROUTERS`, the order they are included in |
| `middleware.py` | The auth guard, `PUBLIC_PATHS` and the cross-site form-post check |
| `deps.py` | `get_db` and `current_user` dependencies |
| `sessions.py` | Session cookie, log-in rate limits and the log-in step |
| `templating.py` | The Jinja2 templates, their filters and `render()` |
| `auth.py`, `chats.py`, `webhook_log.py`, `conversations.py` | Domain helpers the routers use (unchanged) |

A new page gets its own module in `routers/`, added to `ROUTERS`. `tests/test_routes.py` pins the full route list, so update it in the same change when a route is added or renamed.

### Webhook log

The API (`services/api`) writes one `webhook_events` row for every request to `/webhooks/whatsapp`, and deletes rows after `WEBHOOK_LOG_RETENTION_DAYS` (30 by default). The admin only reads that table, from `WEBHOOK_LOG_DATABASE_URL`, falling back to `DATABASE_URL` and then its own database.

Until connecting WhatsApp (WIZ-3) ties each number to one business, the log isn't scoped by business. So only the emails in `WEBHOOK_LOG_ADMIN_EMAILS` can see it. When that list is empty, every signed-in admin can see it in development and test, and nobody can elsewhere.

### Chats

Three panels: users on the left, the selected user's messages in the middle, and their contact info (name and number for now) on the right. The selected chat is in the URL, so it can be linked and survives a refresh. On narrow screens each panel is its own view with a back button, and the contact info opens from the conversation header.

The admin doesn't read the message tables. It checks its own session, then calls the messaging API's conversation endpoints (WIZ-11) server side with `Authorization: Bearer <API_SERVICE_KEY>` and `X-Business-Id`, so each admin only sees their own business's chats; another business's chat shows "Chat not found". Media is opened through the admin too: it redirects to a signed S3 URL, or streams the file from the API when media is stored locally.

Until connecting WhatsApp (WIZ-3) stores each number against a business, `CHATS_BUSINESS_MAP` says which API business id each admin business reads. In development and test, a business that isn't in the map reads `CHATS_FALLBACK_BUSINESS_ID` (the API's `WHATSAPP_BUSINESS_ID`, `default`); elsewhere it sees "Chats appear here once WhatsApp is connected".

The page works without JavaScript; `static/chats.js` adds loading more on scroll and shows times in the viewer's time zone. The contact info panel is its own template (`templates/chats/_details.html`) with an empty `.details-sections` block for the sections that come later.

### Auth guard

One middleware in `wizbot_admin/middleware.py` guards **every** route except the public ones listed in `PUBLIC_PATHS`. New pages and API routes are protected by default:

- `/api/...` without a valid session returns `401`.
- Any other page redirects to `/login?next=<page>`, and after sign-in the user returns to that page (same-site paths only).

Route handlers read the signed-in user from `request.state.user`; `user.business_id` is the tenant to scope data by.

### Security notes

- Wrong email and wrong password give the same message, `Invalid email or password.`, and take the same time.
- Passwords are never stored or logged. Logs carry user and business ids only.
- Log-in is rate-limited per email and IP (default 5 attempts per 5 minutes) and per IP across all emails (default 30 per 5 minutes). Over the limit returns `429` with `Retry-After`. Sign-up shares the per-IP limit.
- Cross-site form posts are rejected by checking the `Origin` header.
- The rate limiter lives in process memory. Move it to Redis or Postgres before running more than one admin instance.
- Tables are created on start-up for now. They move to Alembic migrations with the shared database setup (WIZ-8).

## Environment variables

Set these in `.env` at the repo root (see `.env.example`) or in your shell.

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `APP_ENV` | No | `development` | `development`, `test`, `staging` or `production` |
| `ADMIN_DATABASE_URL` | No | falls back to `DATABASE_URL`, then `sqlite:///./admin-dev.db` | SQLAlchemy URL, e.g. `postgresql+psycopg://wizbot:change-me@localhost:5432/wizbot` |
| `SESSION_SECRET` | **Yes outside development/test** | dev-only fallback | At least 32 random characters. Generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SESSION_TTL_HOURS` | No | `12` | How long a session lasts |
| `SESSION_COOKIE_NAME` | No | `wizbot_session` | Cookie name |
| `SESSION_COOKIE_SECURE` | No | `true` unless `APP_ENV` is `development` or `test` | Send the cookie over HTTPS only |
| `LOGIN_RATE_LIMIT_ATTEMPTS` | No | `5` | Log-in attempts per email and IP per window |
| `LOGIN_RATE_LIMIT_IP_ATTEMPTS` | No | `30` | Log-in and sign-up attempts per IP per window |
| `LOGIN_RATE_LIMIT_WINDOW_SECONDS` | No | `300` | Rate-limit window |
| `API_BASE_URL` | No | `http://localhost:8000` | The messaging API the Chats page reads from |
| `API_SERVICE_KEY` | Yes for Chats | empty | One of the API's `API_SERVICE_KEYS` |
| `CHATS_BUSINESS_MAP` | No | empty | `admin-business-id=api-business-id,...` until WIZ-3 |
| `CHATS_FALLBACK_BUSINESS_ID` | No | `WHATSAPP_BUSINESS_ID`, else `default` | API business for unmapped businesses, development and test only |

The app refuses to start outside development and test without a `SESSION_SECRET` of 32+ characters.

## Run locally

```bash
cd apps/admin
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
set -a; source ../../.env; set +a       # optional: load the repo's .env
uvicorn wizbot_admin.main:app --reload --port 3000
```

Open http://localhost:3000/signup to create an account. With no database configured it uses a local SQLite file, `admin-dev.db`.

With Docker:

```bash
docker build -t wizbot-admin apps/admin
docker run --rm -p 3000:3000 -e SESSION_SECRET=... -e ADMIN_DATABASE_URL=... wizbot-admin
```

## Tests

```bash
cd apps/admin
pytest
```

The tests use an in-memory SQLite database, and a fake of the messaging API's conversation endpoints (`tests/fake_conversations_api.py`) for the Chats page. They cover sign-up, log-in success and failure, log-out (including replaying the old cookie), protected routes, password hashing and rate limiting.
