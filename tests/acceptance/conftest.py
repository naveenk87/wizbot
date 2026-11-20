"""Shared fixtures for the acceptance tests.

The stack is started by run.sh (``make test-acceptance``); these fixtures only
talk to it over HTTP. Override the URLs with environment variables to point the
scenarios at another stack.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

pytest_plugins = [
    "steps.api_steps",
    "steps.graph_mock_steps",
    "steps.browser_steps",
]

FEATURES_DIR = Path(__file__).parent / "features"
JIRA_TAG = re.compile(r"@(WIZ-\d+)\b")


def pytest_configure(config: pytest.Config) -> None:
    # Every @WIZ-n tag in a feature file becomes a pytest marker, so `-m WIZ-9`
    # works under --strict-markers without listing each key in pytest.ini.
    keys = {m for f in FEATURES_DIR.glob("*.feature") for m in JIRA_TAG.findall(f.read_text())}
    for key in sorted(keys):
        config.addinivalue_line("markers", f"{key}: acceptance criteria of Jira issue {key}")


@pytest.fixture(scope="session")
def api_base_url() -> str:
    return os.environ.get("ACCEPTANCE_API_URL", "http://localhost:18000")


@pytest.fixture(scope="session")
def graph_mock_url() -> str:
    return os.environ.get("ACCEPTANCE_GRAPH_MOCK_URL", "http://localhost:18080")


@pytest.fixture(scope="session")
def admin_base_url() -> str | None:
    return os.environ.get("ACCEPTANCE_ADMIN_URL") or None


@pytest.fixture
def api(api_base_url: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=api_base_url, timeout=10) as client:
        yield client


@pytest.fixture
def graph_mock(graph_mock_url: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=graph_mock_url, timeout=10) as client:
        yield client


@pytest.fixture(autouse=True)
def _reset_graph_mock(graph_mock_url: str) -> None:
    """Start every scenario with an empty call log, so assertions only see its own calls."""
    try:
        httpx.delete(f"{graph_mock_url}/__mock/calls", timeout=5)
    except httpx.HTTPError:
        pass  # mock not running (e.g. a browser-only run against another stack)


@pytest.fixture
def scenario_context() -> dict[str, Any]:
    """Scratch space shared by the steps of one scenario (e.g. the last HTTP response)."""
    return {}


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict[str, Any]) -> dict[str, Any]:
    # Lets CI or a sandbox reuse a preinstalled Chromium instead of `playwright install`.
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
    if executable:
        return {**browser_type_launch_args, "executable_path": executable}
    return browser_type_launch_args
