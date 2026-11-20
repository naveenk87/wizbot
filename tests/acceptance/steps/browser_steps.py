"""Steps for browser scenarios in the admin interface (Playwright).

`page` comes from pytest-playwright. On failure it keeps a screenshot and a trace
under tests/acceptance/artifacts/ (see addopts in pytest.ini).
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect
from pytest_bdd import given, parsers, then


@given("the admin interface is running")
def admin_is_running(admin_base_url: str | None) -> None:
    if not admin_base_url:
        pytest.skip("admin interface not in the acceptance stack yet (WIZ-1); set ACCEPTANCE_ADMIN_URL")


@given(parsers.parse("I open the admin page {path}"))
def open_admin_page(page: Page, admin_base_url: str | None, path: str) -> None:
    assert admin_base_url, "ACCEPTANCE_ADMIN_URL is not set"
    page.goto(admin_base_url.rstrip("/") + path)


@then(parsers.parse('I see the heading "{text}"'))
def see_heading(page: Page, text: str) -> None:
    expect(page.get_by_role("heading", name=text)).to_be_visible()
