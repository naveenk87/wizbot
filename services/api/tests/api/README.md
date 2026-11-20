# API tests

API tests make real HTTP requests to the FastAPI app (in-process, through `httpx.AsyncClient`) and
the app talks to a real Postgres database. They carry the `api` marker and live in this folder.

```bash
cd services/api
make test-api                          # start or reuse the test database, migrate, run pytest -m api
make test-api ARGS="-k webhook -x"     # pass extra pytest arguments
make test-api TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db   # your own Postgres, no Docker
make test-db-down                      # stop the test database (its data is thrown away)
```

`make test` (the unit tests) skips everything here unless `TEST_DATABASE_URL` is set.

## How the database works

- `make test-api` starts the `postgres-test` service from the root `docker-compose.yml` (port
  `POSTGRES_TEST_PORT`, default 5433, data in tmpfs) or reuses it if it's already running.
- Once per test session, the public schema is dropped and recreated, then `alembic upgrade head`
  runs. A new migration is therefore exercised by every API test run.
- Before each test, every table except `alembic_version` is truncated and its sequences restart.
  Each test starts with an empty, fully migrated database, whatever earlier tests wrote.

Point `TEST_DATABASE_URL` only at a database you're happy to wipe.

## Fixtures

| Fixture | What it gives you |
| --- | --- |
| `api_client` | `httpx.AsyncClient` bound to the app, with its lifespan (DB engine) running |
| `auth_client` | `api_client` sending `tests.support.auth.auth_headers()` on every request |
| `db_session` | An `AsyncSession` on the test database, for arranging data and checking it afterwards. Commit what you arrange so the app can see it |
| `app`, `settings` | The app under test and its settings, already pointed at the test database. Override `app` in a test module to mount extra routes (see `test_webhook_example.py`) |
| `test_database_url` | The migrated test database URL |

Reusable helpers live in `tests/support/` and are plain functions, so unit and acceptance tests
can use them too:

- `tests.support.whatsapp`: `load_payload`, `signed_webhook`, `change_value`, `payload_names`, `TEST_APP_SECRET`
- `tests.support.auth`: `auth_headers`
- `tests.support.db`: `truncate_all_tables`, `reset_and_migrate`

## Writing an API test

Add a `test_*.py` file in this folder. Test functions are `async` and need no marker: asyncio mode
is `auto`, and everything in this folder gets the `api` marker.

```python
from sqlalchemy import select

from app.models import Conversation  # example model
from tests.support.whatsapp import load_payload, signed_webhook


async def test_incoming_text_creates_a_conversation(api_client, db_session):
    payload = load_payload("text_message", text="Hello", wa_id="447700900999")

    response = await api_client.post("/webhooks/whatsapp", **signed_webhook(payload))

    assert response.status_code == 200
    conversation = await db_session.scalar(select(Conversation))
    assert conversation.wa_id == "447700900999"
```

`signed_webhook()` returns the raw body plus a valid `X-Hub-Signature-256` header for
`TEST_APP_SECRET`, which is the secret the test app is configured with. Pass `app_secret=` to make
a request with a bad signature.

The webhook route itself arrives with WIZ-4. Until then `test_webhook_example.py` posts to a probe
route it mounts on the test app; when the real route lands, point it there.

## Adding a payload fixture

1. Save the webhook body as `tests/fixtures/whatsapp/<name>.json`, in the Cloud API format
   (`object`, `entry[].changes[].value`). Use fake numbers and IDs, never a real customer's.
2. Load it with `load_payload("<name>")`. Keyword arguments replace the common fields: `text`,
   `wa_id`, `message_id`, `phone_number_id`. For anything else, edit the returned dict (it's a fresh
   copy each time).
3. `test_every_payload_fixture_posts_signed` picks it up automatically.

Current fixtures: `text_message`, `image_message`, `status_update` (a `delivered` status).

## Contract tests

`test_contract.py` uses [Schemathesis](https://schemathesis.readthedocs.io/) to call every endpoint
in the app's OpenAPI schema with generated requests and check each response against the schema:
documented status code, content type and body shape, and no 5xx. New routes are covered as soon
as they're in the schema. When a route can return a status it doesn't document (for example
`/health` returning 503), document it with `responses=` on the route instead of loosening the
check. Routes with `include_in_schema=False` aren't tested.
