"""WhatsApp Cloud API webhook: Meta's verify handshake (GET) and signed deliveries (POST).

Purpose:
    The HTTP endpoint Meta calls at /webhooks/whatsapp. It stays thin: the checks and routing
    live in app.services.whatsapp_webhook, and the real work runs in a background processor
    after the 200 has been sent. Every call, accepted or not, is also recorded in the webhook
    call log (app.services.webhook_log) by a background task, so the log never delays or changes
    the response.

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
from app.models.webhook_log import ProcessingResult, SignatureResult
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.webhook_log import (
    WebhookCall,
    WebhookLog,
    record_and_process,
    redact_query,
    signature_result,
)
from app.services.whatsapp_webhook import (
    ROUTED_FIELDS,
    BusinessResolver,
    RoutedDelivery,
    WebhookProcessor,
    route_payload,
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


def _ignored_reason(payload: WebhookPayload) -> str:
    """Why a valid delivery produced nothing to process, for the webhook call log."""
    if payload.object != "whatsapp_business_account":
        return f"unexpected object {payload.object!r}"
    fields = {change.field for entry in payload.entry for change in entry.changes}
    if not fields & set(ROUTED_FIELDS):
        return f"ignored field {', '.join(sorted(fields))}"
    for entry in payload.entry:
        for change in entry.changes:
            value = change.value
            if change.field in ROUTED_FIELDS and (
                value.messages or value.statuses or value.message_echoes
            ):
                return "unknown phone_number_id"
    return "no messages or statuses"


def _business_id(routed: RoutedDelivery) -> str | None:
    for items in (routed.messages, routed.statuses, routed.echoes):
        if items:
            return items[0].business.id
    return None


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
    background_tasks: BackgroundTasks,
    hub_mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    hub_verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    hub_challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> PlainTextResponse:
    """Meta calls this once when the webhook URL is registered. Echo the challenge back
    only if the verify token matches WHATSAPP_WEBHOOK_VERIFY_TOKEN."""
    settings: Settings = request.app.state.settings
    webhook_log: WebhookLog = request.app.state.webhook_log
    call = WebhookCall(
        method="GET",
        response_code=status.HTTP_200_OK,
        signature=SignatureResult.NOT_APPLICABLE,
        result=ProcessingResult.PROCESSED,
        query=redact_query(dict(request.query_params)),
    )
    if (
        hub_mode == "subscribe"
        and hub_challenge is not None
        and verify_token_matches(settings.whatsapp_webhook_verify_token, hub_verify_token)
    ):
        response = PlainTextResponse(hub_challenge)
    else:
        logger.warning("whatsapp webhook verification rejected", extra={"hub_mode": hub_mode})
        response = PlainTextResponse("Forbidden", status_code=status.HTTP_403_FORBIDDEN)
        call.result = ProcessingResult.REJECTED
        if hub_mode != "subscribe":
            call.error = f"hub.mode is {hub_mode!r}, not 'subscribe'"
        elif hub_challenge is None:
            call.error = "hub.challenge is missing"
        else:
            call.error = "verify token did not match"
    call.response_code = response.status_code
    if webhook_log.enabled:
        background_tasks.add_task(record_and_process, webhook_log, call)
    return response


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
    webhook_log: WebhookLog = request.app.state.webhook_log
    body = await request.body()
    valid = signature_is_valid(settings.whatsapp_app_secret, body, x_hub_signature_256)
    call = WebhookCall(
        method="POST",
        response_code=status.HTTP_200_OK,
        signature=signature_result(settings.whatsapp_app_secret, x_hub_signature_256, valid),
        result=ProcessingResult.IGNORED,
        body=body,
    )

    def answer(code: int) -> Response:
        call.response_code = code
        if webhook_log.enabled:
            background_tasks.add_task(record_and_process, webhook_log, call)
        return Response(status_code=code)

    if not valid:
        if not settings.whatsapp_app_secret:
            logger.error("WHATSAPP_APP_SECRET is not set; rejecting all webhook deliveries")
        else:
            logger.warning("whatsapp webhook signature check failed")
        call.result = ProcessingResult.REJECTED
        call.error = f"signature {call.signature.value}"
        return answer(status.HTTP_401_UNAUTHORIZED)

    try:
        payload = WebhookPayload.model_validate(json.loads(body))
    except (ValueError, ValidationError) as exc:
        # json.JSONDecodeError and UnicodeDecodeError are ValueErrors too.
        logger.warning(
            "ignoring malformed whatsapp webhook payload",
            extra={"error": str(exc)[:500], "body_bytes": len(body)},
        )
        call.error = f"malformed payload: {str(exc)[:500]}"
        return answer(status.HTTP_200_OK)

    resolver: BusinessResolver = request.app.state.business_resolver
    processor: WebhookProcessor = request.app.state.webhook_processor
    routed = await route_payload(payload, resolver)
    logger.info(
        "whatsapp webhook accepted",
        extra={
            "messages": len(routed.messages),
            "statuses": len(routed.statuses),
            "echoes": len(routed.echoes),
        },
    )
    if not routed:
        call.error = _ignored_reason(payload)
        return answer(status.HTTP_200_OK)

    call.result = ProcessingResult.PENDING
    call.business_id = _business_id(routed)
    # One task stores the call and then processes it, so processing still runs when the log is
    # disabled or its write fails.
    background_tasks.add_task(record_and_process, webhook_log, call, processor, routed)
    return Response(status_code=status.HTTP_200_OK)
