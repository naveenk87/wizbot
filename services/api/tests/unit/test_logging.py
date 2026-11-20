import json
import logging

import pytest

from app.logging import (
    REQUEST_ID_HEADER,
    JsonFormatter,
    RequestContextMiddleware,
    configure_logging,
    request_id_var,
)


def make_record(**attrs):
    return logging.makeLogRecord({"name": "t", "levelname": "INFO", "msg": "hi", **attrs})


def test_formatter_uses_frozen_clock_for_timestamp(frozen_clock):
    import time

    line = json.loads(JsonFormatter().format(make_record(created=time.time())))
    assert line["timestamp"] == "2026-01-15T09:30:00+00:00"


def test_formatter_omits_request_id_outside_a_request():
    assert "request_id" not in json.loads(JsonFormatter().format(make_record()))


def test_formatter_includes_exception_text():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = make_record(exc_info=sys.exc_info())
    assert "ValueError: boom" in json.loads(JsonFormatter().format(record))["exc_info"]


def test_configure_logging_installs_json_handler():
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        configure_logging("debug")
        assert root.level == logging.DEBUG
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
        assert logging.getLogger("uvicorn.access").disabled
    finally:
        root.handlers, root.level = saved_handlers, saved_level
        logging.getLogger("uvicorn.access").disabled = False


async def run_middleware(scope, inner_status=200):
    """Drive RequestContextMiddleware with a fake ASGI app, no server or HTTP client."""
    seen = {}
    sent = []

    async def inner_app(scope, receive, send):
        seen["request_id"] = request_id_var.get()
        if inner_status is None:
            raise RuntimeError("app crashed")
        await send({"type": "http.response.start", "status": inner_status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    await RequestContextMiddleware(inner_app)(scope, receive, send)
    return seen, sent


def http_scope(headers=()):
    return {"type": "http", "method": "GET", "path": "/x", "headers": list(headers)}


async def test_middleware_propagates_incoming_request_id(caplog):
    caplog.set_level(logging.INFO, logger="wizbot.request")
    seen, sent = await run_middleware(http_scope([(REQUEST_ID_HEADER.encode(), b"abc")]))
    assert seen["request_id"] == "abc"
    assert (REQUEST_ID_HEADER.encode(), b"abc") in sent[0]["headers"]
    assert caplog.records[-1].status == 200
    assert request_id_var.get() is None


async def test_middleware_generates_request_id_when_missing():
    seen, sent = await run_middleware(http_scope())
    assert len(seen["request_id"]) == 32
    assert dict(sent[0]["headers"])[REQUEST_ID_HEADER.encode()] == seen["request_id"].encode()


async def test_middleware_logs_500_when_app_raises(caplog):
    caplog.set_level(logging.INFO, logger="wizbot.request")
    with pytest.raises(RuntimeError):
        await run_middleware(http_scope(), inner_status=None)
    assert caplog.records[-1].status == 500


async def test_middleware_passes_through_non_http_scopes():
    called = []

    async def inner_app(scope, receive, send):
        called.append(scope["type"])

    await RequestContextMiddleware(inner_app)({"type": "lifespan"}, None, None)
    assert called == ["lifespan"]
