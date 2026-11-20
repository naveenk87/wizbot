"""Steps for calling the messaging API."""

from __future__ import annotations

import json
from typing import Any

import httpx
from pytest_bdd import given, parsers, then, when


@given("the stack is running")
def stack_is_running(api: httpx.Client) -> None:
    response = api.get("/health")
    assert response.status_code == 200, f"API is not healthy: {response.status_code} {response.text}"


@when(parsers.parse("I call {path}"))
def call_get(api: httpx.Client, scenario_context: dict[str, Any], path: str) -> None:
    scenario_context["response"] = api.get(path)


@when(parsers.parse("I POST to {path} with JSON:"))
def call_post_json(api: httpx.Client, scenario_context: dict[str, Any], path: str, docstring: str) -> None:
    scenario_context["response"] = api.post(path, json=json.loads(docstring))


@then(parsers.parse("the response status is {status:d}"))
def response_status(scenario_context: dict[str, Any], status: int) -> None:
    response: httpx.Response = scenario_context["response"]
    assert response.status_code == status, response.text


@then(parsers.parse('the response field "{field}" is "{value}"'))
def response_field(scenario_context: dict[str, Any], field: str, value: str) -> None:
    body = scenario_context["response"].json()
    actual: Any = body
    for part in field.split("."):
        actual = actual[part]
    assert str(actual) == value, f"{field} = {actual!r}, expected {value!r} in {body}"


@then(parsers.parse("the database is {state}"))
def database_state(scenario_context: dict[str, Any], state: str) -> None:
    response: httpx.Response = scenario_context["response"]
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.get("database") == state, f"expected database {state!r}, got {body}"
