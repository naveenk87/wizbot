"""WhatsApp Cloud API webhook: Meta's verify handshake (GET) and signed deliveries (POST)."""

from __future__ import annotations

import json
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from app.config import Settings
from app.schemas.whatsapp import WebhookPayload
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


@router.get("", response_class=PlainTextResponse)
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


@router.post("", status_code=status.HTTP_200_OK)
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
