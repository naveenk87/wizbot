"""Example API test: posting a signed WhatsApp webhook payload.

The real webhook route arrives with WIZ-4. Until then these tests post to a probe route that this
module mounts on the test app, which checks the signature the same way the real route will (with
app.services.whatsapp_signature). When WIZ-4 lands, point WEBHOOK_PATH at the real route, drop the
probe, and keep the tests. (WIZ-4 has since landed as app.api.whatsapp; the probe is still here.)

How it is used:
    Run with `make test-api`. The `app` fixture here adds the probe router to the shared app.

Contents:
    A signed text message is accepted and its message types echoed back; every payload fixture
    posts with a valid signature; a signature made with the wrong secret gets 401.
"""

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request

from app.services.whatsapp_signature import SIGNATURE_HEADER, is_valid_signature
from tests.support.whatsapp import change_value, load_payload, payload_names, signed_webhook

WEBHOOK_PATH = "/_test/whatsapp-webhook"

probe = APIRouter()


@probe.post(WEBHOOK_PATH, include_in_schema=False)
async def receive(request: Request) -> dict[str, Any]:
    """Probe route: check the signature, then echo the message types and statuses."""
    body = await request.body()
    secret = request.app.state.settings.whatsapp_app_secret
    if not is_valid_signature(body, request.headers.get(SIGNATURE_HEADER), secret):
        raise HTTPException(status_code=401, detail="invalid signature")
    value = change_value(await request.json())
    return {
        "messages": [m["type"] for m in value.get("messages", [])],
        "statuses": [s["status"] for s in value.get("statuses", [])],
    }


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    """The shared test app with the probe route mounted."""
    app.include_router(probe)
    return app


async def test_signed_text_message_is_accepted(api_client):
    payload = load_payload("text_message", text="Do you deliver on Sundays?")

    response = await api_client.post(WEBHOOK_PATH, **signed_webhook(payload))

    assert response.status_code == 200
    assert response.json() == {"messages": ["text"], "statuses": []}


@pytest.mark.parametrize("name", payload_names())
async def test_every_payload_fixture_posts_signed(api_client, name):
    response = await api_client.post(WEBHOOK_PATH, **signed_webhook(load_payload(name)))

    assert response.status_code == 200


async def test_wrong_signature_is_rejected(api_client):
    request = signed_webhook(load_payload("text_message"), app_secret="not-the-app-secret")

    response = await api_client.post(WEBHOOK_PATH, **request)

    assert response.status_code == 401
