"""WhatsApp Cloud API webhook: Meta's verify handshake (GET) and signed deliveries (POST).

Purpose:
    The HTTP endpoint Meta calls at /webhooks/whatsapp. It stays thin: the checks and routing
    live in app.services.whatsapp_webhook, and the real work runs in a background processor
    after the 200 has been sent.

How it is used:
    Mounted through app.api.router. app.main.create_app calls add_webhook_schemas() and puts the
    business resolver and webhook processor on app.state, which the POST handler reads. Needs
    WHATSAPP_WEBHOOK_VERIFY_TOKEN (GET) and WHATSAPP_APP_SECRET (POST). Tested in
    tests/test_whatsapp_webhook.py and tests/api/test_message_storage.py.

Contents:
    router: the APIRouter, prefix /webhooks/whatsapp.
    add_webhook_schemas(app): add WebhookPayload and the models it uses to the OpenAPI schema.
    verify_webhook(...): GET handshake; echoes hub.challenge when the verify token matches.
    receive_webhook(...): POST; checks the signature, parses, routes and queues the delivery.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, FastAPI, Header, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from app.config import Settings
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.whatsapp_webhook import (
    BusinessResolver,
    WebhookProcessor,
    route_payload,
    run_processor,
    signature_is_valid,
    verify_token_matches,
)

router = APIRouter(prefix="/webhooks/whatsapp", tags=["whatsapp"])
logger = logging.getLogger(__name__)

# The POST body is parsed by hand, after the signature check on the raw bytes, so FastAPI can't
# infer it from a parameter. It is documented here instead, and add_webhook_schemas() puts the
# WebhookPayload models into the OpenAPI components.
_REF_TEMPLATE = "#/components/schemas/{model}"
_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {"schema": {"$ref": _REF_TEMPLATE.format(model="WebhookPayload")}}
    },
}


def add_webhook_schemas(app: FastAPI) -> None:
    """Wrap app.openapi so the schema includes WebhookPayload and the models it uses."""
    build = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = build()
        model_schema = WebhookPayload.model_json_schema(
            mode="validation", ref_template=_REF_TEMPLATE
        )
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        components.update(model_schema.pop("$defs", {}))
        components["WebhookPayload"] = model_schema
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


@router.get(
    "",
    response_class=PlainTextResponse,
    responses={
        200: {"description": "The hub.challenge value, echoed back as plain text."},
        403: {"description": "Wrong or missing verify token, or hub.mode isn't subscribe."},
    },
)
async def verify_webhook(
    request: Request,
    hub_mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    hub_verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    hub_challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> PlainTextResponse:
    """Meta calls this once when the webhook URL is registered. Echo the challenge back
    only if the verify token matches WHATSAPP_WEBHOOK_VERIFY_TOKEN."""
    settings: Settings = request.app.state.settings
    if (
        hub_mode == "subscribe"
        and hub_challenge is not None
        and verify_token_matches(settings.whatsapp_webhook_verify_token, hub_verify_token)
    ):
        return PlainTextResponse(hub_challenge)
    logger.warning("whatsapp webhook verification rejected", extra={"hub_mode": hub_mode})
    return PlainTextResponse("Forbidden", status_code=status.HTTP_403_FORBIDDEN)


@router.post(
    "",
    status_code=status.HTTP_200_OK,
    response_class=Response,
    openapi_extra={"requestBody": _REQUEST_BODY},
    responses={
        200: {
            "description": "Accepted. Also returned for malformed payloads and unknown "
            "numbers, so Meta doesn't retry them.",
            "content": {},
        },
        401: {"description": "Missing or invalid X-Hub-Signature-256.", "content": {}},
    },
)
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Annotated[str | None, Header()] = None,
) -> Response:
    """Check the signature, then hand messages and statuses to background processing and
    return 200 straight away. Anything we can't use still gets 200, so Meta doesn't retry it."""
    settings: Settings = request.app.state.settings
    body = await request.body()

    if not signature_is_valid(settings.whatsapp_app_secret, body, x_hub_signature_256):
        if not settings.whatsapp_app_secret:
            logger.error("WHATSAPP_APP_SECRET is not set; rejecting all webhook deliveries")
        else:
            logger.warning("whatsapp webhook signature check failed")
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        payload = WebhookPayload.model_validate(json.loads(body))
    except (ValueError, ValidationError) as exc:
        # json.JSONDecodeError and UnicodeDecodeError are ValueErrors too.
        logger.warning(
            "ignoring malformed whatsapp webhook payload",
            extra={"error": str(exc)[:500], "body_bytes": len(body)},
        )
        return Response(status_code=status.HTTP_200_OK)

    resolver: BusinessResolver = request.app.state.business_resolver
    processor: WebhookProcessor = request.app.state.webhook_processor
    routed = await route_payload(payload, resolver)
    if routed.messages or routed.statuses:
        background_tasks.add_task(run_processor, processor, routed)
    logger.info(
        "whatsapp webhook accepted",
        extra={"messages": len(routed.messages), "statuses": len(routed.statuses)},
    )
    return Response(status_code=status.HTTP_200_OK)
