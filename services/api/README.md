# Messaging API

Python 3.12 FastAPI service for WhatsApp message ingestion, backed by Postgres through async SQLAlchemy 2.x with Alembic migrations. Dependencies are managed with [uv](https://docs.astral.sh/uv/).

## Layout

```
services/api/
├── app/
│   ├── main.py        create_app() factory and the ASGI app
│   ├── config.py      Settings from environment variables (pydantic-settings)
│   ├── db.py          Async engine, session factory, get_session dependency
│   ├── logging.py     JSON logging and the request ID middleware
│   ├── api/           HTTP routes: /health, /privacy, /webhooks/whatsapp, /v1 conversations and media
│   ├── models/        SQLAlchemy models (Base has stable constraint naming)
│   ├── schemas/       Pydantic payload schemas (WhatsApp webhook request model)
│   └── services/      Business logic, kept out of the routes
├── migrations/        Alembic (async env.py, versions/)
├── tests/             pytest: unit tests, api/ (HTTP + Postgres), support/ helpers, fixtures/
├── Dockerfile         Runs migrations, then uvicorn on port 8000
├── Makefile           run, lint, test, migrate, migration
└── pyproject.toml     Dependencies plus ruff, mypy and pytest config
```

## Run it with Docker

From the repository root:

```bash
docker compose up --build
curl localhost:8000/health   # {"status":"ok","service":"wizbot-api","database":"ok"}
```

Compose starts Postgres and the API. The API container runs `alembic upgrade head` before it starts (set `RUN_MIGRATIONS=false` to skip). OpenAPI docs are at http://localhost:8000/docs.

## Run it locally

```bash
cd services/api
make install                       # uv sync: creates .venv with runtime and dev dependencies
docker compose up -d postgres      # from the repo root, or point DATABASE_URL at your own Postgres
export DATABASE_URL=postgresql+psycopg://wizbot:wizbot@localhost:5432/wizbot
make migrate                       # alembic upgrade head
make run                           # uvicorn with reload on API_PORT (default 8000)
```

Settings are read from environment variables, and from a `.env` file in the directory you run from. The repository's root `.env.example` lists every variable.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | `development`, `test` or `production` |
| `LOG_LEVEL` | `info` | Root log level |
| `API_HOST` / `API_PORT` | `0.0.0.0` / `8000` | Where uvicorn listens |
| `DATABASE_URL` | local Postgres | SQLAlchemy URL. Use the `postgresql+psycopg://` driver, which works async |
| `WHATSAPP_GRAPH_BASE_URL` | `https://graph.facebook.com` | Graph API base, overridden by the acceptance tests' mock |
| `WHATSAPP_API_VERSION` | `v21.0` | Graph API version |
| `WHATSAPP_APP_SECRET` | empty | Meta app secret, used to check `X-Hub-Signature-256` on every webhook POST. Empty means every POST gets 401 |
| `WHATSAPP_WEBHOOK_VERIFY_TOKEN` | empty | Token you choose and enter in Meta when registering the webhook. Empty means verification always gets 403 |
| `WHATSAPP_PHONE_NUMBER_ID` | empty | The phone number whose deliveries are accepted. Others are logged and ignored |
| `WHATSAPP_BUSINESS_ID` | `default` | Business that number belongs to, until WIZ-3 stores numbers per business |
| `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_ACCESS_TOKEN` | empty | Used for sending replies (WIZ-12) |

## WhatsApp webhook

`GET /webhooks/whatsapp` answers Meta's verification handshake, and `POST /webhooks/whatsapp` receives message and status deliveries from the WhatsApp Cloud API.

How a POST is handled:

1. The `X-Hub-Signature-256` header is checked against an HMAC-SHA256 of the raw request body, keyed with `WHATSAPP_APP_SECRET`, using a constant-time compare. A missing or wrong signature gets 401 and nothing is processed.
2. The body is parsed into the Pydantic models in `app/schemas/whatsapp_webhook.py` (entry > changes > value with `metadata.phone_number_id`, `contacts`, `messages`, `statuses`). A malformed body is logged and gets 200, so Meta does not keep retrying it.
3. Each change's `phone_number_id` is resolved to a business. Unknown numbers are logged and ignored, still with 200.
4. Each message and status is handed to a background task, and the 200 goes back before any processing runs. The processor (`app/services/message_store.py`) stores each message: it upserts the contact, finds or creates the business's conversation with that contact, and inserts the message with its type, text, full raw JSON and WhatsApp timestamp. A repeated delivery of the same `wa_message_id` changes nothing. WIZ-3 replaces the settings-based business lookup via `app.state.business_resolver`.
5. Every table (`contacts`, `conversations`, `messages`, `message_status_events`, `media`) carries `business_id`, and the foreign keys include it, so the database refuses to link one business's rows to another's. Types the API doesn't store yet (contacts cards, orders, system messages, anything new) are stored as `unsupported` with their raw JSON; quick-reply `button` taps are stored as `interactive`.

### Statuses

Statuses (`sent`, `delivered`, `read`, `failed`) apply to messages we sent, matched by `wa_message_id` within the business. A message's `status` only moves forward: sent, then delivered, then read. `failed` ranks with `read`, so a failure after delivery is applied, but nothing replaces a read or failed message. Every status goes into `message_status_events` once per message and status, with `applied` saying whether it moved the message, and `error_code`, `error_title` and `error_message` for failures (also copied to the message). A repeated status, a status value we don't know, and a status for a `wa_message_id` we don't have are logged and ignored.

### Media

Image, audio, video, document and sticker messages get a `media` row (`pending`) in the same transaction as the message. After the message is committed, `app/services/media.py` looks the media ID up on the Graph API with `WHATSAPP_ACCESS_TOKEN`, downloads the file, checks it against the SHA-256 the Graph API reports, and saves it with its MIME type, size, SHA-256 and storage path (`stored`). Timeouts, 429 and 5xx responses and storage errors are retried up to `MEDIA_DOWNLOAD_ATTEMPTS` times with exponential backoff from `MEDIA_DOWNLOAD_BACKOFF_SECONDS`; other 4xx responses and files over `MEDIA_MAX_BYTES` are not. A download that doesn't succeed leaves the message in place and the row `failed`, with `attempts` and `last_error`.

**Chat history (WIZ-36).** `app/services/chat_history.py` has `recent_history(session, business_id, conversation_id, before_message_id=..., limit=..., max_age=...)`: the last `limit` messages of that conversation before the given message, both directions, oldest first, as `ChatTurn(role, text, sent_at)`. It skips the message itself, anything later or older than `max_age` before it, reactions, unsupported types and outbound messages that failed; media without a caption becomes `[image]`, `[document]` and so on. The reply code (WIZ-12) passes the result to the shared answer service (`answer_question(..., history=...)`, see apps/admin's README). Settings: `CHAT_HISTORY_MESSAGES` (10), `CHAT_HISTORY_TOKENS` (1000), `CHAT_HISTORY_MAX_AGE_HOURS` (24), `CHAT_HISTORY_RETRIEVAL_TURNS` (1).

**Clearing the AI history (WIZ-43).** `PUT /v1/conversations/{id}/ai-history` with `{"cleared": true, "changed_by": ...}` sets `conversations.history_cleared_at` to now; `recent_history` then leaves out every message sent at or before it, and the auto-reply worker's `first_reply` only counts replies after it (so the welcome line is sent again). The customer summary is kept (clear it separately). `{"cleared": false}` removes the cutoff. Messages are never deleted and the Chats page still shows them; conversations carry `history_cleared_at`. Another business's chat is a `404`.

**Customer stages (WIZ-39).** Each contact has a stage: `enquirer` (no row, the default), `booked`, `staying` or `past`, with the business's confirmed `check_in`/`check_out` dates, in `customer_stages`; every change is appended to `customer_stage_events` with its `source` (`admin`, `schedule`, later `booking`) and `changed_by`. Both link to the contact through `(business_id, contact_id)` with `ON DELETE CASCADE`, and stage values are never logged. Routes (service key + `X-Business-Id`, another business's contact is a 404): `GET /v1/contacts/{contact_id}/stage` (`{stage, label, check_in, check_out, changed_at, changed_by, source}`), `PUT` the same path (`{stage, check_in?, check_out?, changed_by?, source?: "admin" | "booking"}`, `check_out >= check_in` or 422; the same stage and dates again writes nothing; a date-only change updates the row without an event) and `GET .../stage/events` (newest first). `GET /v1/conversations[/{id}]` include `contact.stage`. An hourly job (`app/services/customer_stages.py` `advance_loop`, started in the lifespan) moves `booked` to `staying` on the check-in date and `booked`/`staying` to `past` the day after check-out, by the date in `CUSTOMER_STAGE_TIMEZONE`, recording `source = schedule`; stages without dates only change when the admin changes them. Nothing that answers customers writes a stage. Settings: `CUSTOMER_STAGES_ENABLED` (true), `CUSTOMER_STAGE_AUTO_ADVANCE` (true; either false turns the job off), `CUSTOMER_STAGE_TIMEZONE` (Europe/London, checked at start-up), `CUSTOMER_STAGE_CHECK_INTERVAL_SECONDS` (3600).

**Customer summaries (WIZ-38).** `customer_summaries` keeps one short summary per contact of what the customer has told the business, as JSON `data` (`name`, `address`, `travelling_from`, `stay {check_in, check_out, nights}`, `party {adults, children, notes}`, `special_requests`, `other_details`, `language`; strings up to 200 characters, lists up to 10 items, else 422), with `summarised_through_message_id`, `summarised_at`, `model` and `admin_edited_fields`. It links to the contact through `(business_id, contact_id)` with `ON DELETE CASCADE`. Routes (service key + `X-Business-Id`, another business's contact is a 404): `GET /v1/contacts/{contact_id}/summary` (404 `No summary yet` before the first one), `PUT` (`{data, summarised_through_message_id?, summarised_at?, model?}` from the admin's summariser; fields in `admin_edited_fields` keep their stored value), `PATCH` (an admin's corrections: only the fields present change, `null` clears one, each is added to `admin_edited_fields`; creates the summary if needed) and `DELETE` (204). The summary is generated by the admin (`wizbot_admin.customer_summary`) and never logged here; the admin's LLM call log (WIZ-41) keeps the prompts that contain it for `LLM_CALL_LOG_RETENTION_DAYS` (14), which `/privacy` also states. A daily clean-up (`app/services/customer_summaries.py` `purge_loop`) deletes summaries whose contact was last seen more than `CUSTOMER_SUMMARY_RETENTION_DAYS` (90, `0` keeps them) ago; the `/privacy` page states that period.

`MEDIA_STORAGE_BACKEND=local` (the default) writes files under `MEDIA_LOCAL_DIR` (`var/media`, ignored by git) and stores the path relative to it. `MEDIA_STORAGE_BACKEND=s3` puts them in `MEDIA_S3_BUCKET` under `MEDIA_S3_PREFIX` and stores `s3://bucket/key`. Set `MEDIA_S3_ENDPOINT_URL` for an S3-compatible store such as MinIO or R2. Credentials come from boto3's usual sources (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`, or an instance role).

**RESET CHAT (WIZ-50).** A text message that says exactly `RESET CHAT` (uppercase, one space; spaces and full stops around it are ignored) is never stored: `app/services/chat_reset.py` deletes the customer's media files and their `contacts` row, which cascades to the conversation, messages, status events, media rows, reply jobs, summary, stage and stage history and availability check, then sends "Data wiped. You will be considered as a new customer from now." through `SendService.send_unstored_text` without saving it, so the next message gets the first-reply welcome line. It is sent whatever the auto-reply switches say. The webhook call log and the admin's LLM call log are kept until their retention ends. A repeat of the command older than the contact's first message is ignored. `CHAT_RESET_ENABLED=false` stores the text as an ordinary message.

### Settings

- **`WHATSAPP_WEBHOOK_VERIFY_TOKEN`**: any random string you make up, for example `openssl rand -hex 32`. You type the same value into Meta when you register the webhook.
- **`WHATSAPP_APP_SECRET`**: in the [Meta developer dashboard](https://developers.facebook.com/apps/), open your app, then **App settings > Basic > App secret > Show**. Keep it out of git: set it in `.env` or your deployment's secrets.
- **`WHATSAPP_PHONE_NUMBER_ID`**: under **WhatsApp > API Setup**, the "Phone number ID" (not the phone number itself).

## Conversations API (/v1)

Read-only routes for the admin interface and the chatbot, grouped under the `conversations` and `media` tags in `/docs`:

| Route | Returns |
| --- | --- |
| `GET /v1/conversations?limit=&cursor=&q=` | The business's conversations, newest last message first: contact (`wa_id`, `name`) and a preview of the latest message. `q` matches the number or name. |
| `GET /v1/conversations/{id}` | One conversation, same shape. |
| `GET /v1/conversations/{id}/messages?limit=&cursor=&order=asc\|desc` | Messages with direction, type, text, timestamps, status, delivery error and media summary. `asc` (default) is oldest first; `desc` gives a chat's latest page, then older ones. |
| `POST /v1/conversations/{id}/messages` | Sends `{"text": "..."}` (1 to 4096 characters) to the customer (WIZ-12) and returns the stored message (`201`, status `sent`). `422` with type `outside_service_window` when the customer's last message is more than 24 hours old (nothing is stored or sent); `502` with the failed message when WhatsApp refuses it; `503` when WhatsApp isn't configured. See "Sending messages" below. |
| `GET /v1/media/{id}` | A short-lived URL for a stored file (`MEDIA_URL_TTL_SECONDS`, default 300). S3 files get a presigned S3 URL; local files get a signed `/v1/media/{id}/content` link. `409` while the file isn't downloaded. |

**Auth.** Callers send a key from `API_SERVICE_KEYS` as `Authorization: Bearer <key>` and the business they act for as `X-Business-Id`; missing or wrong values are `401`. The admin backend checks its own sign-in session, then calls the API server side. Every query is scoped to that business, so another business's conversation or media is a `404`.

**Pagination.** `limit` is 1 to 200 (default 50). Each page has `next_cursor`; pass it back as `cursor` until it is `null`. Cursors are keyset positions on (timestamp, id), so pages never overlap, and a cursor only works for the list and order that produced it (`400` otherwise).

## Sending messages (WIZ-12)

`app/services/whatsapp_send.py` is the one way WizBot sends a message. `SendService.send_text(business_id, conversation_id, text)` is used by the route above and, through `send_reply`, by the auto-reply worker. Each send:

1. Checks the conversation belongs to the business and that the customer wrote within `WHATSAPP_SERVICE_WINDOW_HOURS` (24, WhatsApp's customer service window). Outside it free-form text is refused before anything is stored; template messages are a later task.
2. **Saves first** (WIZ-28's rule): inserts the outbound message with its text, status `pending` and no `wa_message_id`, and moves the conversation's `last_message_at`. So Chats shows what was attempted even if the call never answers.
3. Calls `POST /{WHATSAPP_PHONE_NUMBER_ID}/messages` with `WHATSAPP_ACCESS_TOKEN`. HTTP 429, 5xx, Meta's rate-limit / unavailable codes (2, 4, 80007, 130429, 131016) and connection failures are retried up to `WHATSAPP_SEND_ATTEMPTS` (3) with backoff from `WHATSAPP_SEND_BACKOFF_SECONDS` (1s, doubling). A read timeout (`WHATSAPP_SEND_TIMEOUT_SECONDS`, 15) is not retried, because Meta may already have sent it.
4. Stores the returned wamid and moves the row to `sent`; later status webhooks move it to `delivered` / `read`. A refused send keeps the row as `failed` with Meta's code and message (for example `131030` "Recipient phone number not in allowed list" on Meta's test number, or `131047` outside the window).

A status webhook can arrive before step 4 is saved. When its wamid is unknown and the business has a `pending` send, the webhook processor looks again every 0.25s for up to `WHATSAPP_STATUS_MATCH_WAIT_SECONDS` (3) before giving up, so the status lands on the right row. Statuses for messages sent outside WizBot (the Meta page, WhatsApp Manager) are still ignored; showing a placeholder for those is the rest of WIZ-28.

The access token is only ever put in the `Authorization` header: never logged, stored or put in an error. Logs carry ids and statuses, never the message text.

## Auto-replies (WIZ-40)

Every new inbound message gets a `reply_jobs` row in the same transaction as the message, so a repeated delivery never queues a second reply and a restart never loses one. A worker in the lifespan (only when `AUTO_REPLY_ENABLED=true`) claims due jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, so two API tasks never answer the same message, and puts jobs whose worker died back in the queue after `AUTO_REPLY_LEASE_SECONDS`.

For each job it skips (and records why) when auto-replies are off for the business or paused for the chat, the message has no text, it is older than `AUTO_REPLY_MAX_AGE_SECONDS`, a newer message in the same burst will answer it (`superseded`), or the chat reached `AUTO_REPLY_MAX_PER_CONVERSATION_PER_HOUR`. Otherwise it builds the context here (the burst joined as the question, the stage, the summary and `recent_history`), asks the admin for the reply with `POST /internal/replies` (`ADMIN_BASE_URL`, `ADMIN_INTERNAL_KEY`), and sends the answer, or `AUTO_REPLY_FALLBACK_TEXT` for `no_answer` / `nothing_relevant` (once per chat per `AUTO_REPLY_FALLBACK_COOLDOWN_MINUTES`). Timeouts and an unreachable admin are retried with backoff up to `AUTO_REPLY_MAX_ATTEMPTS`, then get the fallback. After a sent reply it asks the admin to refresh the customer summary. Logs carry ids and statuses, never message or reply text.

**Never the same message twice in a row (WIZ-80).** The body carries `last_reply`, the last message we sent in the chat (bot or team, however old, but not failed sends or anything before the AI history was cleared), and the admin rewords an answer that only repeats it. Just before sending, whatever is about to go out, fallback, deposit and handoff texts included, is compared with it once more (`same_reply`, the same rule as the admin's) and is not sent when it is the same: the job is skipped with reason `repeated`. A handoff still pauses the chat.

#### Handoff to a person (WIZ-77)

When the admin's handoff check says the customer needs a person (status `handoff`, with `handoff_reason` `asked_for_human`, `rude`, `agitated` or `unhappy_with_reply`), the worker sends `AUTO_REPLY_HANDOFF_TEXT` (default "One of our team members will get back to you shortly.", after the short welcome on a first reply) and pauses the chat in the same transaction, with `conversations.auto_reply_paused_reason` = `handoff:<reason>` and `auto_reply_paused_at`. It has no cooldown. Later messages are skipped (`paused`) and get no reply at all until a team member presses Resume on the Chats page, which clears the reason. Pausing also skips the chat's queued jobs. The check itself runs in the admin (`AUTO_REPLY_HANDOFF_ENABLED` there). There is no notification yet.

A team member replying from the WhatsApp Business app pauses the chat too (reason `team_replied`). Meta sends those messages as `smb_message_echoes` webhooks, only for a number on both the app and the Cloud API ("coexistence"): subscribe to that field (step 5 below). The echo is stored as an outbound message, so Chats and the chat history show it. As a fallback, a status for a wamid WizBot never sent pauses the chat the same way (`TEAM_REPLY_PAUSE_ON_UNKNOWN_STATUS`, default `true`). WizBot's own sends never count: their wamids are stored, and the RESET CHAT confirmation, which has no row, is remembered in memory. An echo or status older than the customer's first message (a chat started again after RESET CHAT) is ignored. The admin's own Pause has reason `admin`.

Sending goes through a `ReplySender` (`create_app(reply_sender=...)`), by default WIZ-12's send service (below). Auto-replies still start off: set `AUTO_REPLY_ENABLED=true` and turn them on for the business on the admin's Chats page.

| Route | What it does |
| --- | --- |
| `GET /v1/auto-replies` | The business's switch: `enabled` (off until set), `globally_enabled` (`AUTO_REPLY_ENABLED`), who changed it and when. |
| `PUT /v1/auto-replies` | `{enabled, updated_by}` turns it on or off. |
| `PUT /v1/conversations/{id}/auto-reply` | `{paused}` pauses or resumes one chat; another business's chat is a `404`. |

Messages in `GET /v1/conversations/{id}/messages` carry `reply` (an inbound message's job: status, skip reason, answer status, fallback or answer, the outbound message) and `auto_reply` (an outbound message a job sent); conversations carry `auto_reply_paused`.

## Room availability and rates from MeruSync Book Now (WIZ-49)

Grand Beach Villa's channel manager, MeruSync, has no published API. Its Book Now booking page (`https://app.merusync.com/booknow/grand-beach-villa-24726`) loads every room's allocation, bookings and nightly price for a date range from one JSON endpoint, with no login, and that is what WizBot reads (WIZ-47's calendar feeds were replaced because the property feed only showed whole-property closures and each room needed its own secret URL):

```
POST https://app.merusync.com/booknow/Home/GetAvailableRooms
{"Adult": 1, "Child": 0, "NoOfRooms": "1", "RoomId": 0, "SupplierId": "12358",
 "ArrivalDate": "2026-12-16", "DepartureDate": "2026-12-19"}
```

**The endpoint is undocumented and MeruSync's terms were not checked**: it may change without notice. The parser fails closed, so a changed response is a fetch error like an HTTP error: the last good copy is kept, goes stale, and `consecutive_failures` climbs. No guest data is sent. The cloud sandbox can't reach `app.merusync.com`, so tests use a response recorded on 2026-12-08 (`tests/fixtures/merusync/`).

What is read (see `app/services/availability.py`): `lstBookNowRoomDetail` is a JSON string; its `BookNowRoomRatePlanDetails[]` has one entry per room with `RateDetails[]` per night. A night is **taken** when `TotalAllocation` is 0, `Booked >= TotalAllocation`, or `StopSell` / `RoomStopSell` is set; a night missing from the response is taken too. **Rates** come from `InvoiceAddons` (another JSON string): the "Accommodation" row with the room's `RoomRatePlanId` has a `"YYYY.MM.DD"` key per night whose value starts with the INR nightly rate (`"2596,0.00:..."`). That is the direct booking-engine price for up to `AdultInPrice` adults; each extra adult adds `ExtraAdultPrice` (500) a night. OTA prices differ, and no taxes come back for this property.

**Full House:** MeruSync zeroes Rooms 1 to 6 on nights the Full House is booked, and the Full House on nights any of them is booked; Room 7 is separate. A `full_house` unit's `covers` repeats that rule from the `Booked` counts, in case MeruSync ever stops zeroing them.

Set `AVAILABILITY_ENABLED=true` and `AVAILABILITY_PROPERTIES`, plain JSON per business id (no secret: the supplier id is in the public Book Now page). Grand Beach Villa:

```json
{"default": {
  "supplier_id": "12358",
  "book_url": "https://app.merusync.com/booknow/grand-beach-villa-24726",
  "units": [
    {"key": "room-1", "unit": "Room 1", "room_id": 23898, "room_code": "R1"},
    {"key": "room-2", "unit": "Room 2", "room_id": 23899, "room_code": "R2"},
    {"key": "room-3", "unit": "Room 3", "room_id": 23900, "room_code": "R3"},
    {"key": "room-4", "unit": "Room 4", "room_id": 23901, "room_code": "R4"},
    {"key": "room-5", "unit": "Room 5", "room_id": 23902, "room_code": "R5"},
    {"key": "room-6", "unit": "Room 6", "room_id": 23903, "room_code": "R6"},
    {"key": "room-7", "unit": "Room 7", "room_id": 24633, "room_code": "R7"},
    {"key": "full-house", "unit": "Full House", "room_id": 23904, "scope": "full_house", "covers": ["room-1", "room-2", "room-3", "room-4", "room-5", "room-6"]}
  ]
}}
```

A unit is matched by `room_id`, else `room_name`, else its `unit` name. `book_url` on a unit overrides the property's link. `room_code` (R1..R7) matches WIZ-48's bookings for later.

`availability_loop` makes **one request per business** every `AVAILABILITY_POLL_SECONDS` (900, every 15 minutes; WIZ-63) for today up to `AVAILABILITY_HORIZON_DAYS` (120) ahead, with a `AVAILABILITY_FETCH_TIMEOUT_SECONDS` (15) timeout and up to `AVAILABILITY_FETCH_ATTEMPTS` tries with backoff, and stores each unit's taken nights, nightly rates and price terms in `availability_feeds` (one row per unit) with `fetched_at`. A failed fetch records the error and keeps the last good copy; a configured room missing from the response fails on its own. Data older than `AVAILABILITY_STALE_MINUTES` (45) is stale: enough for one failed poll (the next try comes about 16 minutes later) before guests get the fallback. On AWS both are Terraform variables (`availability_poll_seconds`, `availability_stale_minutes`).

The reply worker adds the snapshot to the `POST /internal/replies` body when the business has a property; the admin reads the dates, works out which rooms are free and their totals, and returns the check, which is kept per contact in `availability_checks` (with the quoted totals). `availability_unconfirmed` (stale or missing data) sends the fallback.

| Route | What it does |
| --- | --- |
| `GET /v1/availability` | The business's units as cached: status (`not_configured`, `ok`, `stale`, `unavailable`), the property's `book_url`, `known_until` (the first night not fetched yet, so not known to be free), and per unit (`feeds[]`) its taken nights as `[start, end)` ranges, `rates` (ISO date to nightly rate), `currency`, `adults_in_price`, `max_adults`, `capacity` (adults and children), `extra_adult_price`, `covers`, last status and error, data age. Reading never fetches. |
| `POST /v1/availability/refresh` | Fetch the business's units now, then the same JSON. |
| `GET /v1/contacts/{id}/availability-check` | The contact's last check (dates, free and taken units, quoted `prices`, data age), or `404`. |

### Register the webhook with Meta

1. Deploy the API somewhere Meta can reach over HTTPS. For local testing, expose it with a tunnel such as `cloudflared tunnel --url http://localhost:8000` or `ngrok http 8000`.
2. Start the API with `WHATSAPP_WEBHOOK_VERIFY_TOKEN` and `WHATSAPP_APP_SECRET` set.
3. In the Meta developer dashboard, open your app, then **WhatsApp > Configuration > Webhook > Edit**.
4. Set **Callback URL** to `https://<your-host>/webhooks/whatsapp` and **Verify token** to your `WHATSAPP_WEBHOOK_VERIFY_TOKEN`, then click **Verify and save**. Meta sends the GET handshake, and the API echoes the challenge back.
5. Under **Webhook fields**, click **Subscribe** next to `messages`. That one field carries both incoming messages and delivery statuses. On a number that is also in the WhatsApp Business app, also subscribe to `smb_message_echoes`, so a team member's reply from the app pauses that chat's auto-replies (WIZ-77).
6. Send a WhatsApp message to your business number. The API logs `whatsapp webhook accepted` and `whatsapp message received`.

To try it without Meta, sign a sample payload yourself:

```bash
BODY=$(cat tests/fixtures/text_message.json)
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$WHATSAPP_APP_SECRET" | awk '{print $2}')
curl -i -H "X-Hub-Signature-256: sha256=$SIG" -H 'Content-Type: application/json' \
  --data-binary "$BODY" localhost:8000/webhooks/whatsapp
```

## Development

```bash
make test        # pytest (uses in-memory SQLite, no Postgres needed; API tests are skipped)
make test-api    # API tests: real HTTP calls against a disposable, migrated Postgres (needs Docker)
make lint        # ruff check, ruff format --check, mypy --strict
make format      # apply ruff fixes and formatting
make migration m="add conversations table"   # autogenerate a migration from the models
```

New models go in `app/models/` and must be imported in `app/models/__init__.py` so autogenerate sees them.

How to write an API test, use the shared fixtures and add a WhatsApp payload fixture: [tests/api/README.md](tests/api/README.md).

## Logging

Every log line is a JSON object with `timestamp`, `level`, `logger`, `message` and, during a request, `request_id`. Fields passed with `logger.info("...", extra={...})` are added as keys. The request ID comes from an incoming `X-Request-ID` header or is generated, and is echoed back in the response's `X-Request-ID` header. One `request` line is logged per request with method, path, status and duration.
