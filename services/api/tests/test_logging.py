"""Unit tests for app.logging: request IDs and the JSON log format.

Purpose:
    Checks the X-Request-ID header is echoed or generated, and that JsonFormatter writes the
    message, level, request ID and `extra=` fields.

How it is used:
    Run with `make test`; uses the `client` fixture from tests/conftest.py.

Contents:
    An incoming X-Request-ID is echoed back; without one, each response gets a new ID.
    JsonFormatter output has the formatted message, level, request ID and extra fields.
"""

import json
import logging

from app.logging import JsonFormatter, request_id_var


def test_response_echoes_incoming_request_id(client):
    response = client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert response.headers["x-request-id"] == "abc-123"


def test_request_id_is_generated_when_missing(client):
    first = client.get("/health").headers["x-request-id"]
    second = client.get("/health").headers["x-request-id"]
    assert first and second and first != second


def test_json_formatter_includes_request_id_and_extra_fields():
    record = logging.makeLogRecord(
        {"name": "t", "levelname": "INFO", "msg": "hello %s", "args": ("world",), "phone": "123"}
    )
    token = request_id_var.set("req-1")
    try:
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert line["message"] == "hello world"
    assert line["level"] == "info"
    assert line["request_id"] == "req-1"
    assert line["phone"] == "123"
