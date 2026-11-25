# Admin interface

The backend admin interface (WIZ-1), where a business signs up, signs in, connects WhatsApp and manages its knowledge base.

## Stack

- **Python 3.12+ with FastAPI**, matching the messaging API in `services/api/`.
- **Server-rendered pages** with Jinja2 templates and one stylesheet (`wizbot_admin/static/admin.css`). No JavaScript build step. The look follows the WhatsApp Business web style (teal-green header band, light grey canvas, white panels, green pill buttons, light and dark themes) with WizBot's own speech-bubble mark, not any WhatsApp logo.
- **SQLAlchemy 2** on **Postgres** (SQLite works for local development and tests), with **pgvector** for knowledge search.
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
| `GET /knowledge` | Knowledge (WIZ-6): add text, a file or a URL, see each item's status and chunk count, delete items, try a test question (`?question=`) |
| `POST /knowledge` | The add form (multipart: `type` = `text`, `file` or `url`, `title`, `text`, `file`, `url`) |
| `GET /knowledge/_rows` | The list's rows as an HTML fragment, which the page re-fetches while items are processing |
| `POST /knowledge/{id}/delete` | Deletes an item from the page |
| `GET /api/knowledge` | JSON list of this business's items, newest first |
| `POST /api/knowledge` | Add an item: JSON `{"type": "text", "title", "text"}` or `{"type": "url", "url", "title"?}`, or multipart for any type including `file`. `201` with the item (status `pending`); `422` or `413` with `detail` and `field` |
| `GET /api/knowledge/{id}`, `DELETE /api/knowledge/{id}` | One item (with its text), or delete it and its chunks (`204`; `503` keeps it if the vector database can't be reached) |
| `POST /api/knowledge/search` | Test question `{"question"}`: the top chunks and their source items (`503` until retrieval is connected) |
| `GET /health` | Health check |

### Code layout

`wizbot_admin/main.py` only builds the app (WIZ-30): it sets `app.state` (settings, the messaging API client, the database engine and session factory, the webhook log reader and the rate limiters), adds the auth guard, mounts `static/` and includes the routers. Each feature has its own router, and handlers read shared objects from `request.app.state`.

| Module | What's in it |
| --- | --- |
| `routers/auth.py` | `/login`, `/signup`, `/logout` pages and `/api/auth/*`, `/api/me` |
| `routers/dashboard.py` | `/` and `/health` |
| `routers/chats.py` | Every `/chats` route. `/chats/_rows` and `/chats/media/{id}` stay above `/chats/{conversation_id}` so they match first |
| `routers/webhook_log.py` | `/webhook-log` pages and `/api/webhook-events` |
| `routers/knowledge.py` | `/knowledge` page and `/api/knowledge` |
| `routers/__init__.py` | `ROUTERS`, the order they are included in |
| `middleware.py` | The auth guard, `PUBLIC_PATHS` and the cross-site form-post check |
| `deps.py` | `get_db` and `current_user` dependencies |
| `sessions.py` | Session cookie, log-in rate limits and the log-in step |
| `templating.py` | The Jinja2 templates, their filters and `render()` |
| `auth.py`, `chats.py`, `webhook_log.py`, `conversations.py` | Domain helpers the routers use (unchanged) |
| `knowledge.py` | Knowledge limits and checks, storage, and the `KnowledgePipeline` interface ingestion implements |

A new page gets its own module in `routers/`, added to `ROUTERS`. `tests/test_routes.py` pins the full route list, so update it in the same change when a route is added or renamed.

### Webhook log

The API (`services/api`) writes one `webhook_events` row for every request to `/webhooks/whatsapp`, and deletes rows after `WEBHOOK_LOG_RETENTION_DAYS` (30 by default). The admin only reads that table, from `WEBHOOK_LOG_DATABASE_URL`, falling back to `DATABASE_URL` and then its own database.

Until connecting WhatsApp (WIZ-3) ties each number to one business, the log isn't scoped by business. So only the emails in `WEBHOOK_LOG_ADMIN_EMAILS` can see it. When that list is empty, every signed-in admin can see it in development and test, and nobody can elsewhere.

### Chats

Three panels: users on the left, the selected user's messages in the middle, and their contact info (name and number for now) on the right. The selected chat is in the URL, so it can be linked and survives a refresh. On narrow screens each panel is its own view with a back button, and the contact info opens from the conversation header.

The admin doesn't read the message tables. It checks its own session, then calls the messaging API's conversation endpoints (WIZ-11) server side with `Authorization: Bearer <API_SERVICE_KEY>` and `X-Business-Id`, so each admin only sees their own business's chats; another business's chat shows "Chat not found". Media is opened through the admin too: it redirects to a signed S3 URL, or streams the file from the API when media is stored locally.

Until connecting WhatsApp (WIZ-3) stores each number against a business, `CHATS_BUSINESS_MAP` says which API business id each admin business reads. In development and test, a business that isn't in the map reads `CHATS_FALLBACK_BUSINESS_ID` (the API's `WHATSAPP_BUSINESS_ID`, `default`); elsewhere it sees "Chats appear here once WhatsApp is connected".

The page works without JavaScript; `static/chats.js` adds loading more on scroll and shows times in the viewer's time zone. The contact info panel is its own template (`templates/chats/_details.html`) with an empty `.details-sections` block for the sections that come later.

### Knowledge

Admins add what the chatbot answers from as pasted text, an uploaded file (PDF, DOCX or TXT) or a URL. The text option is a full-width, resizable text area (18 rows, scrolls for long content) with a title and a live character count against `KNOWLEDGE_MAX_TEXT_CHARS` (200,000). Characters are counted as Unicode code points with `\n` line endings, the same way in the browser and on the server. The form blocks empty or over-limit text with a message, and the server rejects it too (`422` empty, `413` over the limit). Uploads are checked on the server by extension, by their first bytes (a `.pdf` must start `%PDF-`, a `.docx` must be a zip with `word/document.xml`, a `.txt` must be UTF-8) and against `KNOWLEDGE_MAX_FILE_MB`. URLs must be `http(s)` with a host and no credentials.

Each item is stored in `knowledge_items` with status `pending` and handed to the ingestion pipeline on `app.state.knowledge`. The page re-fetches its list while anything is pending or processing, so `ready` (with the chunk count) and `failed` (with the error) show without a reload. Everything is scoped to the admin's business; another business's item is a 404, and test-question results from another business's items are dropped even if retrieval returned them.

Ingestion and retrieval (WIZ-5) are described in the next section.

Uploaded files are kept in the database for now (10 MB limit); move them to object storage if limits grow.

### Knowledge ingestion and search (WIZ-5)

`wizbot_admin/ingestion/` implements `knowledge.KnowledgePipeline`. `create_app` builds it with `ingestion.build_pipeline(settings)` unless a pipeline is passed as `create_app(knowledge=...)`.

**Flow.** `submit(item)` queues the item on a small thread pool (`KNOWLEDGE_WORKERS`) and returns at once. A worker marks it `processing`, extracts the text, chunks it, embeds the chunks, replaces the item's chunks in the vector store, then marks it `ready` with the chunk count, or `failed` with a message the admin can act on (no text found, too long, address refused, embedding service unreachable). Items left `pending` or `processing` when the app stopped are queued again on start-up. Re-ingesting an item replaces its chunks (they are swapped in one transaction under the item's row lock), so nothing is duplicated. Deleting an item deletes its chunks first; on Postgres the chunk rows also reference the item with `ON DELETE CASCADE`.

**Extraction** (`ingestion/extract.py`):

| Source | How it is split | Kept with each chunk |
| --- | --- | --- |
| Pasted text, TXT | Markdown-style `#` heading lines, then paragraphs | Heading path, e.g. `Delivery > Fees` |
| PDF (pypdf) | Page by page | Page number |
| DOCX (python-docx) | Title and Heading 1-9 styles; tables become `\|` rows | Heading path |
| Web page | `h1`-`h6`; script, style, nav, header, footer, aside and forms are dropped; tables become `\|` rows, list items `-` lines | Heading path (text before the first heading uses the page `<title>`) |

A URL can also point at a PDF, a Word document or plain text. Scanned PDFs without a text layer fail with a message asking for OCR. A DOCX that would unzip to more than 200 MB is refused.

**Chunking** (`ingestion/chunking.py`). Text is normalised first (`\n` line endings, runs of spaces collapsed, at most one blank line). Each section is then split recursively: at paragraphs (blank lines) first, then lines, then sentences, then words, and mid-word only for a single "word" longer than a chunk. Pieces are packed into chunks of about `KNOWLEDGE_CHUNK_TOKENS` (500) tokens, and every chunk after the first in a section starts with the last `KNOWLEDGE_CHUNK_OVERLAP_TOKENS` (75) or so of the one before, cut at a sentence start where possible, else at a word. A question paragraph and the answer after it (an FAQ entry), and tables, stay in one chunk when they fit. Chunks don't cross headings or pages, are numbered from 0 across the item, and empty ones are dropped. Tokens are counted with the embedding model's tokenizer: tiktoken for OpenAI models, or an approximate regex tokenizer (about one token per four letters) for the hashing embedder or if tiktoken can't load. The text sent to the model is prefixed with the item title and the chunk's heading, so short chunks keep their context.

**Limits.** Pasted text is checked against `KNOWLEDGE_MAX_TEXT_CHARS` (200,000) by the page and again by the pipeline, so nothing over it is indexed. Text extracted from a file or web page is capped at `KNOWLEDGE_MAX_EXTRACTED_CHARS` (1,000,000) to bound embedding cost.

**Fetching URLs safely** (`ingestion/fetch.py`). The server fetches whatever address an admin adds, so each request and every redirect (at most 5) is checked: only `http`/`https` on ports 80 and 443, no user name or password, and the host must resolve only to public addresses. Private, loopback, link-local (including the cloud metadata address `169.254.169.254` and `fd00:ec2::254`), carrier-grade NAT, multicast, reserved and unspecified addresses are refused, as are IPv4 addresses hidden in IPv6 (mapped, 6to4, NAT64, Teredo). If any address a name resolves to is internal, the name is refused. The request then goes to the address that was checked (the URL host is replaced by the IP, with the `Host` header and TLS server name kept, so certificates are still verified against the real name). DNS can't answer differently between the check and the connection. Proxy environment variables are ignored, the body is capped at `KNOWLEDGE_URL_MAX_MB` (5), requests time out after `KNOWLEDGE_URL_TIMEOUT_SECONDS` (15), and only HTML, plain text, Markdown, PDF and DOCX responses are read.

**Embedding provider** (`ingestion/embeddings.py`, interface `Embedder`: `name`, `dimensions`, `tokenizer`, `embed_documents(texts)`, `embed_query(text)`):

- `EMBEDDING_PROVIDER=openai`: any OpenAI-compatible `POST {EMBEDDING_API_BASE_URL}/embeddings` endpoint, such as OpenAI itself, or a gateway or local server like LiteLLM or Ollama. The default model is `text-embedding-3-small` with 1536 dimensions. Requests are batched (64 texts) and 429/5xx responses are retried twice. Set `EMBEDDING_SEND_DIMENSIONS=false` for models that don't accept a `dimensions` parameter.
- `EMBEDDING_PROVIDER=hashing`: an offline embedder that hashes words and word pairs (384 dimensions). It needs no key and is deterministic, but its search quality is far below a real model. It is the default in `APP_ENV=development` only.
- Not set, outside development: `NotConnectedPipeline` is used. Items are saved and stay `pending`, test questions say retrieval isn't connected, and the items are picked up on the first start with a provider configured.

To add another provider, implement `Embedder` and return it from `make_embedder`.

**Vector store** (`ingestion/vector_store.py`, interface `VectorStore`: `setup`, `replace`, `delete`, `search`, `count`). Every search is filtered by `business_id`, and the business on a chunk row is read from the item's own row, never from the caller.

- **pgvector** (the default when the admin database is Postgres; `KNOWLEDGE_VECTOR_STORE=auto` or `pgvector`). On start-up the admin runs `CREATE EXTENSION IF NOT EXISTS vector` and creates `knowledge_chunks` (`business_id`, `item_id`, `chunk_index`, `text`, `heading`, `page`, `token_count`, `embedding_model`, `embedding vector(N)`, unique on `item_id, chunk_index`) with a `business_id` index and an HNSW cosine index. The database role needs permission to create the extension once. On RDS the master user can, and pgvector is available on RDS for PostgreSQL 15.2 and later. Locally, `docker compose` runs the `pgvector/pgvector:pg16` image. With pgvector 0.8+ the search uses iterative index scans, so a business with few chunks still gets a full page of results. If the embedding dimensions change (a new model), start-up refuses with a message: drop `knowledge_chunks` and re-add the knowledge.
- **sql** (the default on SQLite): vectors stored as JSON and compared in Python. It is fine for development and tests, but not for production volumes.

To add another vector database, implement `VectorStore` and pass it as `IngestionPipeline(..., vector_store=...)`.

**Search.** `search(business_id, question, limit)` embeds the question and returns the nearest chunks from that business, with their cosine score, heading and page. The admin also drops anything that isn't one of the business's items. The Knowledge page shows the heading or page beside each result.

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
| `KNOWLEDGE_MAX_TEXT_CHARS` | No | `200000` | Longest pasted text for one knowledge item. Ingestion (WIZ-5) reads the same setting |
| `KNOWLEDGE_MAX_FILE_MB` | No | `10` | Largest knowledge file upload |
| `KNOWLEDGE_CHUNK_TOKENS` | No | `500` | Target chunk size in tokens |
| `KNOWLEDGE_CHUNK_OVERLAP_TOKENS` | No | `75` | Tokens each chunk repeats from the one before (at most half the chunk size) |
| `KNOWLEDGE_MAX_EXTRACTED_CHARS` | No | `1000000` | Most text taken from one file or web page |
| `KNOWLEDGE_URL_MAX_MB` | No | `5` | Largest web page or file fetched for a URL item |
| `KNOWLEDGE_URL_TIMEOUT_SECONDS` | No | `15` | Timeout for fetching a URL item |
| `KNOWLEDGE_WORKERS` | No | `2` | Background ingestion threads |
| `KNOWLEDGE_VECTOR_STORE` | No | `auto` | `auto` (pgvector on Postgres, else `sql`), `pgvector` or `sql` |
| `EMBEDDING_PROVIDER` | Yes for knowledge outside development | `hashing` in development, else none | `openai` (any OpenAI-compatible API) or `hashing` (offline, for development) |
| `EMBEDDING_MODEL` | No | `text-embedding-3-small` | Model name sent to the provider |
| `EMBEDDING_API_KEY` | Yes for `openai` | empty | API key, sent as `Authorization: Bearer` |
| `EMBEDDING_API_BASE_URL` | No | `https://api.openai.com/v1` | Base URL of the OpenAI-compatible API |
| `EMBEDDING_DIMENSIONS` | No | `1536` for `openai`, `384` for `hashing` | Vector size; must match the model |
| `EMBEDDING_SEND_DIMENSIONS` | No | `true` | Send `dimensions` in the request (turn off for models that reject it) |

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

The tests use an in-memory SQLite database, a fake of the messaging API's conversation endpoints (`tests/fake_conversations_api.py`) for the Chats page, and a fake ingestion pipeline (`tests/fake_knowledge_pipeline.py`) for the Knowledge page. The ingestion tests (`tests/test_ingestion_*.py`) run the real pipeline with the offline hashing embedder in place of a model, fake DNS and HTTP for URLs (nothing leaves the machine), and an OpenAI-style mock for the provider client.

The pgvector tests run only when `KNOWLEDGE_TEST_DATABASE_URL` points at a Postgres with pgvector, and they empty the admin tables there:

```bash
docker compose --profile test up -d postgres-test
KNOWLEDGE_TEST_DATABASE_URL=postgresql+psycopg://wizbot:wizbot@localhost:5433/wizbot_test pytest tests/test_ingestion_pgvector.py
```

CI's `admin` job runs them against a `pgvector/pgvector:pg16` service. They cover sign-up, log-in success and failure, log-out (including replaying the old cookie), protected routes, password hashing and rate limiting.
