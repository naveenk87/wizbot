# Acceptance tests

End-to-end tests that check Jira acceptance criteria against the running stack (WIZ-17).
They are written in Gherkin and run with [pytest-bdd](https://pytest-bdd.readthedocs.io/),
so a ticket is done when its feature file passes.

## Running them

You need Docker (with Compose v2) and Python 3.12 or newer. From the repo root:

```bash
make test-acceptance                 # everything
make test-acceptance TAG=WIZ-9       # one Jira ticket's scenarios
make test-acceptance ARGS="-k health -x -v"   # any other pytest arguments
```

`make test-acceptance` runs [`run.sh`](run.sh), which:

1. creates `tests/acceptance/.venv` with the pinned [`requirements.txt`](requirements.txt) and installs Playwright's Chromium (first run only),
2. builds and starts the stack in [`docker-compose.yml`](docker-compose.yml) and waits until every health check passes,
3. runs the scenarios,
4. stops the stack and deletes its data, whether the tests passed or not. On failure it prints the last 100 log lines of each service first.

Set `KEEP_STACK=1` to leave the stack running after a run (for debugging), and stop it later with `make test-acceptance-down`.

## The stack

| Service | What it is | Port on your machine |
| --- | --- | --- |
| `postgres` | Postgres 16, data in memory, fresh every run | not exposed |
| `api` | The messaging API, built from `services/api/` | `18000` (`ACCEPTANCE_API_PORT`) |
| `graph-mock` | Recording mock of the WhatsApp Graph API ([`graph_mock/app.py`](graph_mock/app.py)) | `18080` (`ACCEPTANCE_GRAPH_MOCK_PORT`) |
| `admin` | The admin interface, commented out until WIZ-1 exists | `13000` |

The compose project is called `wizbot-acceptance`, so it never clashes with a dev stack.

**Contract for the API image** (so the stack works once WIZ-8 lands):

- `services/api/Dockerfile` exists and serves the API on port 8000, with `python` on the `PATH` (the health check uses it).
- `GET /health` returns 200 and a JSON body with `"database": "ok"` when Postgres is reachable.
- The API reads `DATABASE_URL` and the `WHATSAPP_*` variables from `.env.example`, and sends every Graph API call to `WHATSAPP_GRAPH_BASE_URL` (`https://graph.facebook.com` in production, `http://graph-mock:8080` here).

Until `services/api/Dockerfile` exists, `make test-acceptance` stops with a message saying so.

## Feature files and Jira

One feature file per Jira ticket, one scenario per acceptance criterion.

- **File name:** `features/<KEY>_<short_name>.feature`, e.g. `features/WIZ-9_store_inbound_messages.feature`.
- **Tag:** put the Jira key as a tag on the `Feature:` line, e.g. `@WIZ-9`. Every scenario in the file inherits it, which is what `TAG=WIZ-9` (pytest `-m WIZ-9`) selects. Tags are registered as pytest markers automatically, so there is nothing else to configure.
- **Scenarios:** one per acceptance criterion. Copy the criterion as a comment above the scenario so a reviewer can tick it off in Jira:

```gherkin
@WIZ-9 @api
Feature: Store inbound messages
  Messages that WhatsApp delivers to the webhook are stored in Postgres.

  # AC: An inbound text message is stored with its sender, text and timestamp.
  Scenario: An inbound text message is stored
    Given the stack is running
    When I POST to /webhooks/whatsapp with JSON:
      """
      {"object": "whatsapp_business_account", "entry": []}
      """
    Then the response status is 200
```

- **Extra tags:** `@api` for HTTP scenarios, `@browser` for Playwright scenarios.

Every `.feature` file in `features/` is collected automatically by [`test_acceptance.py`](test_acceptance.py). Steps live in `steps/`, grouped by what they talk to (`api_steps.py`, `graph_mock_steps.py`, `browser_steps.py`). Reuse an existing step before writing a new one; if you add a new step module, list it in `pytest_plugins` in [`conftest.py`](conftest.py).

Current features:

| File | Ticket | Status |
| --- | --- | --- |
| `WIZ-8_health_check.feature` | WIZ-8 | Example: `GET /health` reports the database is ok. Passes once WIZ-8 ships `/health`. |
| `WIZ-17_graph_api_mock.feature` | WIZ-17 | Self-tests for the Graph API mock. |
| `WIZ-2_admin_login.feature` | WIZ-2 | Placeholder browser scenario, skips itself until the admin app is in the stack. |

## Asserting on WhatsApp messages

The API never talks to Meta in these tests. Everything it sends to the Graph API is recorded by `graph-mock`, which answers sends with a realistic `{"messages": [{"id": "wamid.mock-1"}]}` response. The call log is cleared before every scenario. Ready-made steps:

```gherkin
Then WhatsApp received 1 message
And WhatsApp received a text message to "447700900123" containing "Hello"
Then WhatsApp received no messages
Given WhatsApp will reject the next send with status 400
```

The steps wait up to 5 seconds for calls, so asynchronous sends work. For anything else, the mock's own endpoints are:

- `GET /__mock/calls?path=/messages`: recorded calls (method, path, query, headers, JSON body), oldest first
- `DELETE /__mock/calls`: clear calls and stubs
- `POST /__mock/stubs` with `{"method": "POST", "path": "/v21.0/<id>/messages", "status": 400, "body": {...}, "times": 1}`: override the next matching response

## Browser scenarios

Browser scenarios use [Playwright for Python](https://playwright.dev/python/) through `pytest-playwright`, with the `page` fixture. Tag them `@browser`, and start them with `Given the admin interface is running`, which skips the scenario until `ACCEPTANCE_ADMIN_URL` is set (it will be once the admin app is added to the stack).

When a browser scenario fails, a screenshot and a Playwright trace are saved in `tests/acceptance/artifacts/<test name>/` (`test-failed-1.png`, `trace.zip`). Open a trace with `.venv/bin/playwright show-trace <path>/trace.zip`. The folder is cleared at the start of each run and is git-ignored; CI should upload it as a build artefact.

## Environment variables

| Variable | Default | Use |
| --- | --- | --- |
| `TAG` | | (make only) Jira key to select, e.g. `WIZ-9` |
| `ARGS` | | (make only) extra pytest arguments |
| `KEEP_STACK` | `0` | `1` leaves the stack running after the run |
| `ACCEPTANCE_API_PORT`, `ACCEPTANCE_GRAPH_MOCK_PORT` | `18000`, `18080` | Host ports for the stack |
| `ACCEPTANCE_API_URL`, `ACCEPTANCE_GRAPH_MOCK_URL`, `ACCEPTANCE_ADMIN_URL` | from the ports | Point the scenarios at another stack |
| `ACCEPTANCE_WAIT_TIMEOUT` | `120` | Seconds to wait for health checks |
| `API_BUILD_CONTEXT` | `../../services/api` | Build the API from another folder |
| `COMPOSE_FILE` | `docker-compose.yml` | Layer a compose override, e.g. `docker-compose.yml:local.yml` |
| `PLAYWRIGHT_CHROMIUM_EXECUTABLE` | | Use an installed Chromium instead of `playwright install chromium` |

On a bare Linux CI runner, Chromium may also need system libraries: run `tests/acceptance/.venv/bin/playwright install --with-deps chromium` once before the tests.
