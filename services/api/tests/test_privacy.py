"""Unit tests for the public privacy policy page (GET /privacy, WIZ-37).

Purpose:
    Checks the page is public HTML, uses the operator settings, escapes them, handles a missing
    contact email, and stays out of the OpenAPI schema.

How it is used:
    Run with `make test`; uses the SQLite `client` fixture from tests/conftest.py.

Contents:
    Tests for status, content type, settings substitution, escaping and schema exclusion.
"""

from fastapi.testclient import TestClient

from app.api.privacy import render_privacy_policy
from app.main import create_app
from tests.conftest import make_settings


def test_privacy_page_is_public_html(client):
    response = client.get("/privacy")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Privacy policy</h1>" in response.text
    assert "WhatsApp" in response.text


def test_privacy_page_needs_no_auth_header(client):
    response = client.get("/privacy", headers={})
    assert response.status_code == 200


def test_privacy_page_uses_operator_and_contact_settings():
    settings = make_settings(
        privacy_operator_name="Acme Bot", privacy_contact_email="privacy@example.com"
    )
    with TestClient(create_app(settings)) as client:
        text = client.get("/privacy").text
    assert "Acme Bot provides" in text
    assert 'href="mailto:privacy@example.com"' in text


def test_privacy_page_without_email_has_no_mailto():
    text = render_privacy_policy(make_settings(privacy_contact_email=""))
    assert "mailto:" not in text
    assert "contact the business you messaged" in text


def test_privacy_page_escapes_settings():
    text = render_privacy_policy(
        make_settings(privacy_operator_name="<b>X</b>", privacy_contact_email='a"@x.com')
    )
    assert "<b>X</b>" not in text
    assert "&lt;b&gt;X&lt;/b&gt;" in text
    assert 'mailto:a&quot;@x.com"' in text


def test_privacy_page_states_webhook_log_retention():
    assert "deleted after 7 days" in render_privacy_policy(
        make_settings(webhook_log_retention_days=7)
    )
    assert "until they are deleted" in render_privacy_policy(
        make_settings(webhook_log_retention_days=0)
    )


def test_privacy_page_is_not_in_openapi_schema(client):
    assert "/privacy" not in client.get("/openapi.json").json()["paths"]


def test_privacy_page_explains_reset_chat():
    text = render_privacy_policy(make_settings())
    assert "<strong>RESET CHAT</strong>" in text
    assert "not deleted by this" in text
