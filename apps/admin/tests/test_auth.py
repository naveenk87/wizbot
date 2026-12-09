"""Tests for admin sign-up, log-in, log-out and sessions (WIZ-2).

Purpose:
    Checks the account and session rules in wizbot_admin through the pages and the JSON API.

How it is used:
    Run with `pytest` from apps/admin; uses the fixtures in tests/conftest.py.

Contents:
    Sign-up creates a linked business and owner and signs in, by API or form; duplicate
    emails and bad input are rejected. Cookies are HttpOnly and SameSite, Secure outside
    development, and production needs a session secret. Log-in works by API and form, only
    redirects on-site, and gives the same error for a wrong email or password. Log-out and
    expiry invalidate the session; protected routes need one (401 or redirect); cross-site
    posts are blocked. Passwords are Argon2id-hashed and never logged. Log-in is rate limited
    per account and per IP, and /health is public. db(app): a session on the app's database.
"""

import logging

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from wizbot_admin.main import create_app
from wizbot_admin.models import AdminSession, AdminUser, Business

from .conftest import PASSWORD, make_settings

COOKIE = "wizbot_session"


def db(app) -> Session:
    """A session on the app's database, for checking stored rows."""
    return Session(app.state.engine)


# ----- Sign-up -----


def test_signup_creates_linked_business_and_logs_in(client, app, signup):
    resp = signup()
    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == "owner@example.com"
    assert body["business"]["name"] == "Acme Bakery"
    assert COOKIE in resp.cookies

    with db(app) as s:
        user = s.scalar(select(AdminUser))
        business = s.scalar(select(Business))
        assert user.business_id == business.id
        assert user.role == "owner"

    # Logged in straight away.
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["business"]["id"] == business.id


def test_signup_page_form_creates_account_and_redirects(client, app):
    page = client.get("/signup")
    assert page.status_code == 200
    resp = client.post(
        "/signup",
        data={"business_name": "Corner Shop", "email": "Shop@Example.com", "password": PASSWORD},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    home = client.get("/")
    assert home.status_code == 200
    assert "Corner Shop" in home.text
    with db(app) as s:
        assert s.scalar(select(AdminUser.email)) == "shop@example.com"


def test_signup_rejects_duplicate_email(client, signup):
    assert signup().status_code == 201
    client.cookies.clear()
    resp = signup(email="OWNER@example.com")
    assert resp.status_code == 409


def test_signup_validates_input(signup):
    assert signup(password="short").status_code == 400
    assert signup(email="not-an-email").status_code == 400
    assert signup(business_name="  ").status_code == 400


def test_cookie_is_http_only_and_same_site(signup):
    header = signup().headers["set-cookie"].lower()
    assert "httponly" in header
    assert "samesite=lax" in header


def test_cookie_is_secure_outside_development():
    settings = make_settings(app_env="production", session_cookie_secure=True)
    with TestClient(create_app(settings), base_url="https://testserver") as c:
        resp = c.post(
            "/api/auth/signup",
            json={"business_name": "B", "email": "a@example.com", "password": PASSWORD},
        )
        assert "secure" in resp.headers["set-cookie"].lower()


def test_production_requires_session_secret():
    import pytest

    with pytest.raises(RuntimeError):
        create_app(make_settings(app_env="production", session_secret=""))


# ----- Log-in -----


def test_login_success_api(client, signup):
    signup()
    client.cookies.clear()
    resp = client.post("/api/auth/login", json={"email": "owner@example.com", "password": PASSWORD})
    assert resp.status_code == 200
    assert COOKIE in resp.cookies
    assert client.get("/api/me").status_code == 200


def test_login_success_page_redirects_to_next(client, signup):
    signup()
    client.cookies.clear()
    resp = client.post(
        "/login", data={"email": "owner@example.com", "password": PASSWORD, "next": "/knowledge"}
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/knowledge"


def test_login_next_rejects_offsite_redirect(client, signup):
    signup()
    client.cookies.clear()
    for target in ["https://evil.example", "//evil.example", "/\\evil.example"]:
        resp = client.post(
            "/login", data={"email": "owner@example.com", "password": PASSWORD, "next": target}
        )
        assert resp.headers["location"] == "/"
        client.cookies.clear()


def test_login_failure_gives_same_error_for_wrong_email_and_password(client, signup):
    signup()
    client.cookies.clear()
    wrong_pw = client.post("/api/auth/login", json={"email": "owner@example.com", "password": "nope-nope"})
    wrong_email = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": PASSWORD})
    assert wrong_pw.status_code == wrong_email.status_code == 401
    assert wrong_pw.json() == wrong_email.json() == {"detail": "Invalid email or password."}
    assert COOKIE not in wrong_pw.cookies


def test_login_failure_page_shows_error(client, signup):
    signup()
    client.cookies.clear()
    resp = client.post("/login", data={"email": "owner@example.com", "password": "wrong-password"})
    assert resp.status_code == 401
    assert "Invalid email or password." in resp.text


def test_login_page_has_sign_in_heading(client):
    resp = client.get("/login")
    assert resp.status_code == 200
    assert "<h1>Sign in</h1>" in resp.text


# ----- Log-out -----


def test_logout_invalidates_old_session_cookie(client, app, signup):
    signup()
    old_token = client.cookies.get(COOKIE)
    assert client.get("/api/me").status_code == 200

    resp = client.post("/api/auth/logout")
    assert resp.status_code == 204
    with db(app) as s:
        assert s.scalar(select(AdminSession)) is None

    # Replaying the old cookie no longer works.
    client.cookies.clear()
    client.cookies.set(COOKIE, old_token)
    assert client.get("/api/me").status_code == 401


def test_logout_page_redirects_to_login(client, signup):
    signup()
    resp = client.post("/logout")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"
    assert client.get("/").status_code == 303


def test_expired_session_is_rejected(client, app, signup):
    from datetime import datetime, timedelta, timezone

    signup()
    with db(app) as s:
        session = s.scalar(select(AdminSession))
        session.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        s.commit()
    assert client.get("/api/me").status_code == 401


# ----- Guard -----


def test_protected_api_route_returns_401_without_session(client):
    assert client.get("/api/me").status_code == 401
    # Unknown API routes are guarded too, so new routes are protected by default.
    assert client.get("/api/anything").status_code == 401


def test_protected_api_route_rejects_forged_cookie(client):
    client.cookies.set(COOKIE, "forged-token")
    assert client.get("/api/me").status_code == 401


def test_protected_page_redirects_to_login(client):
    resp = client.get("/settings?tab=whatsapp")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=/settings%3Ftab%3Dwhatsapp"


def test_cross_site_post_is_blocked(client, signup):
    signup()
    resp = client.post("/logout", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403


# ----- Passwords -----


def test_password_is_hashed_with_argon2_and_never_logged(client, app, signup, caplog):
    caplog.set_level(logging.DEBUG)
    signup()
    client.cookies.clear()
    client.post("/api/auth/login", json={"email": "owner@example.com", "password": PASSWORD})
    client.post("/api/auth/login", json={"email": "owner@example.com", "password": "wrong-guess"})
    with db(app) as s:
        stored = s.scalar(select(AdminUser.password_hash))
    assert stored.startswith("$argon2id$")
    assert PASSWORD not in stored
    assert PASSWORD not in caplog.text
    assert "wrong-guess" not in caplog.text


# ----- Rate limiting -----


def test_login_is_rate_limited_per_account():
    app = create_app(make_settings(login_rate_limit_attempts=3))
    with TestClient(app) as c:
        c.post("/api/auth/signup", json={"business_name": "B", "email": "a@example.com", "password": PASSWORD})
        c.cookies.clear()
        for _ in range(3):
            assert c.post("/api/auth/login", json={"email": "a@example.com", "password": "bad-guess"}).status_code == 401
        blocked = c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0
        page = c.post("/login", data={"email": "a@example.com", "password": PASSWORD})
        assert page.status_code == 429


def test_login_is_rate_limited_per_ip():
    app = create_app(make_settings(login_rate_limit_ip_attempts=4))
    with TestClient(app) as c:
        for i in range(4):
            c.post("/api/auth/login", json={"email": f"u{i}@example.com", "password": "x" * 8})
        assert c.post("/api/auth/login", json={"email": "new@example.com", "password": "x" * 8}).status_code == 429


def test_successful_login_resets_account_limit():
    app = create_app(make_settings(login_rate_limit_attempts=3))
    with TestClient(app) as c:
        c.post("/api/auth/signup", json={"business_name": "B", "email": "a@example.com", "password": PASSWORD})
        c.cookies.clear()
        for _ in range(2):
            c.post("/api/auth/login", json={"email": "a@example.com", "password": "bad-guess"})
        assert c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD}).status_code == 200
        c.cookies.clear()
        for _ in range(2):
            assert c.post("/api/auth/login", json={"email": "a@example.com", "password": "bad-guess"}).status_code == 401


def test_rate_limiter_window_expires():
    from wizbot_admin.security import RateLimiter

    now = [0.0]
    limiter = RateLimiter(2, 60, clock=lambda: now[0])
    assert limiter.hit("k") is None
    assert limiter.hit("k") is None
    assert limiter.hit("k") is not None
    now[0] = 61
    assert limiter.hit("k") is None


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_dashboard_has_no_connect_whatsapp_option(client, signup):
    """WIZ-57: the "Connect WhatsApp" placeholder is gone from the dashboard."""
    signup()
    html = client.get("/").text
    assert '<a class="todo-title" href="/chats">Chats</a>' in html
    assert "Connect WhatsApp" not in html
