"""Records every call to /webhooks/whatsapp in webhook_events, for the admin's Webhook log (WIZ-24).

Purpose:
    The webhook handlers only fill in a small WebhookCall (the raw bytes, method, signature
    result and response code) and hand it to a background task, so logging never delays or
    changes the answer Meta gets. The background task parses the body, pulls out the fields the
    admin page filters on (event type, numbers, wamid), inserts the row, and, for deliveries
    that go on to processing, records whether processing succeeded. A logging failure is
    logged and swallowed: it never stops a message from being processed.

    Only the body and the query string are stored. The signature header, any other header, the
    app secret and the verify token (redacted from the query string) are never written.

How it is used:
    app.main puts a WebhookLog on app.state.webhook_log in the lifespan (a disabled one when
    WEBHOOK_LOG_ENABLED is false) and runs purge_loop() to delete rows older than
    WEBHOOK_LOG_RETENTION_DAYS. app.api.whatsapp builds a WebhookCall per request and calls
    record_and_process() as a background task. Tested in tests/test_webhook_log.py and
    tests/api/test_webhook_log.py.

Contents:
    WebhookCall: what the handler knows about one request when it answers.
    Extracted, extract(data): the event type, numbers and wamid found in a parsed body.
    WebhookLog: insert(call), finish(event_id, result, error) and purge(now).
    record_and_process(log, call, processor, routed): the background task for one call.
    purge_loop(log, interval_seconds): delete expired rows every interval until cancelled.
    signature_result(app_secret, header, valid): classify the signature check.
    redact_query(params): query parameters with hub.verify_token hidden.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.webhook_log import (
    ProcessingResult,
    SignatureResult,
    WebhookEvent,
    WebhookEventType,
)
from app.services.whatsapp_webhook import RoutedDelivery, WebhookProcessor, run_processor

logger = logging.getLogger(__name__)

REDACTED = "[redacted]"
_SECRET_QUERY_PARAMS = {"hub.verify_token"}
_MAX_ERROR_CHARS = 2000


def signature_result(app_secret: str, header: str | None, valid: bool) -> SignatureResult:
    """Classify a POST's signature check for the log."""
    if valid:
        return SignatureResult.VALID
    if not app_secret:
        return SignatureResult.NOT_CONFIGURED
    if not header:
        return SignatureResult.MISSING
    return SignatureResult.INVALID


def redact_query(params: dict[str, str]) -> dict[str, str]:
    """The query parameters, with the verify token replaced so it is never stored."""
    return {k: (REDACTED if k in _SECRET_QUERY_PARAMS else v) for k, v in params.items()}


@dataclass
class WebhookCall:
    """What the webhook handler knows about one request at the moment it answers."""

    method: str
    response_code: int
    signature: SignatureResult
    result: ProcessingResult
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    body: bytes = b""
    query: dict[str, str] | None = None
    error: str | None = None
    business_id: str | None = None


@dataclass
class Extracted:
    """The filterable fields found in a webhook body."""

    event_type: WebhookEventType = WebhookEventType.OTHER
    phone_number_id: str | None = None
    display_phone_number: str | None = None
    contact_number: str | None = None
    wamid: str | None = None


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _str(value: Any, limit: int) -> str | None:
    return str(value)[:limit] if isinstance(value, str | int) and value != "" else None


def extract(data: Any) -> Extracted:
    """Pull the event type, business number, customer number and first wamid out of a body.

    Works on any JSON, not only valid WebhookPayloads, so rejected and malformed calls still
    get whatever fields they have. A call with messages is a "message" call, one with only
    statuses a "status" call, and anything else "other".
    """
    found = Extracted()
    if not isinstance(data, dict):
        return found
    messages: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    for entry in _dicts(data.get("entry")):
        for change in _dicts(entry.get("changes")):
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            if isinstance(metadata, dict) and found.phone_number_id is None:
                found.phone_number_id = _str(metadata.get("phone_number_id"), 64)
                found.display_phone_number = _str(metadata.get("display_phone_number"), 32)
            messages.extend(_dicts(value.get("messages")))
            statuses.extend(_dicts(value.get("statuses")))
    if messages:
        found.event_type = WebhookEventType.MESSAGE
        found.wamid = _str(messages[0].get("id"), 256)
        found.contact_number = _str(messages[0].get("from"), 32)
    elif statuses:
        found.event_type = WebhookEventType.STATUS
        found.wamid = _str(statuses[0].get("id"), 256)
        found.contact_number = _str(statuses[0].get("recipient_id"), 32)
    return found


class WebhookLog:
    """Writes webhook_events rows. Every method logs and swallows database errors."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession] | None,
        *,
        retention_days: int = 30,
        max_body_bytes: int = 256 * 1024,
    ) -> None:
        """A log writing through `sessionmaker`; None makes a disabled log that writes nothing."""
        self.sessionmaker = sessionmaker
        self.retention_days = retention_days
        self.max_body_bytes = max_body_bytes

    @property
    def enabled(self) -> bool:
        """False for a disabled log (WEBHOOK_LOG_ENABLED=false)."""
        return self.sessionmaker is not None

    def build(self, call: WebhookCall) -> WebhookEvent:
        """The row for `call`, with its body decoded and its fields extracted."""
        body = call.body
        truncated = len(body) > self.max_body_bytes
        parsed: Any = None
        if body and not truncated:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
        found = extract(parsed)
        raw = body[: self.max_body_bytes].decode("utf-8", errors="replace") if body else None
        if call.method == "GET":
            found.event_type = WebhookEventType.VERIFICATION
        return WebhookEvent(
            id=uuid.uuid4(),
            received_at=call.received_at,
            method=call.method,
            signature_result=call.signature,
            response_code=call.response_code,
            event_type=found.event_type,
            processing_result=call.result,
            processing_error=call.error[:_MAX_ERROR_CHARS] if call.error else None,
            business_id=call.business_id,
            phone_number_id=found.phone_number_id,
            display_phone_number=found.display_phone_number,
            contact_number=found.contact_number,
            wamid=found.wamid,
            query_params=call.query,
            raw_body=raw,
            body=parsed,
            body_bytes=len(body),
            body_truncated=truncated,
        )

    async def insert(self, call: WebhookCall) -> uuid.UUID | None:
        """Store `call`; returns the row id, or None if the log is disabled or the write failed."""
        if self.sessionmaker is None:
            return None
        try:
            row = self.build(call)
            async with self.sessionmaker() as session, session.begin():
                session.add(row)
            return row.id
        except Exception:
            logger.exception("failed to record webhook call", extra={"method": call.method})
            return None

    async def finish(
        self, event_id: uuid.UUID | None, result: ProcessingResult, error: str | None = None
    ) -> None:
        """Record how background processing of a stored call ended."""
        if self.sessionmaker is None or event_id is None:
            return
        try:
            async with self.sessionmaker() as session, session.begin():
                await session.execute(
                    update(WebhookEvent)
                    .where(WebhookEvent.id == event_id)
                    .values(
                        processing_result=result,
                        processing_error=error[:_MAX_ERROR_CHARS] if error else None,
                    )
                )
        except Exception:
            logger.exception("failed to update webhook call", extra={"event_id": str(event_id)})

    async def purge(self, now: datetime | None = None) -> int:
        """Delete rows older than the retention period; returns how many. 0 days keeps all."""
        if self.sessionmaker is None or self.retention_days <= 0:
            return 0
        cutoff = (now or datetime.now(UTC)) - timedelta(days=self.retention_days)
        async with self.sessionmaker() as session, session.begin():
            result = await session.execute(
                delete(WebhookEvent).where(WebhookEvent.received_at < cutoff)
            )
        deleted = int(getattr(result, "rowcount", 0) or 0)
        if deleted:
            logger.info("purged old webhook calls", extra={"deleted": deleted})
        return deleted


async def record_and_process(
    log: WebhookLog,
    call: WebhookCall,
    processor: WebhookProcessor | None = None,
    routed: RoutedDelivery | None = None,
) -> None:
    """Background task for one webhook call: store it, then process it if there is anything to.

    The row is stored before processing starts, as "pending", so it shows on the admin page
    straight away; it is then marked "processed", or "failed" with the errors.
    """
    event_id = await log.insert(call)
    if processor is None or routed is None:
        return
    errors = await run_processor(processor, routed)
    if errors:
        await log.finish(event_id, ProcessingResult.FAILED, "\n".join(errors))
    else:
        await log.finish(event_id, ProcessingResult.PROCESSED)


async def purge_loop(log: WebhookLog, interval_seconds: float) -> None:
    """Delete expired rows now and then every `interval_seconds`, until cancelled."""
    while True:
        try:
            await log.purge()
        except Exception:
            logger.exception("failed to purge old webhook calls")
        await asyncio.sleep(interval_seconds)
