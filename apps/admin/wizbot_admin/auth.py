"""Sign-up, log-in, log-out and session lookup.

Purpose:
    The account rules for the admin app (WIZ-2): validate sign-ups, create a business with its
    first owner, check passwords, and issue, look up and end server-side sessions.

How it is used:
    wizbot_admin.main calls these from its page and JSON routes and its auth guard middleware,
    passing a SQLAlchemy Session and the session secret. Tested in tests/test_auth.py.

Contents:
    AuthError: a user-facing error with an HTTP status code.
    SignupData: the sign-up fields.
    normalize_email(email): trim and lower-case an email address.
    validate_signup(data): check and clean sign-up input, or raise AuthError.
    sign_up(db, data): create the business and its owner account.
    authenticate(db, email, password): the user for correct credentials, or AuthError (401).
    create_session(db, user, secret, ttl_hours): store a session and return its cookie token.
    user_for_token(db, token, secret): the signed-in user for a cookie token, or None.
    end_session(db, token, secret): delete the session behind a cookie token.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import AdminSession, AdminUser, Business, utcnow
from .security import (
    hash_password,
    hash_session_token,
    needs_rehash,
    new_session_token,
    verify_password,
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024  # bounds hashing cost for absurd inputs
INVALID_CREDENTIALS = "Invalid email or password."


class AuthError(Exception):
    """A sign-up or log-in error to show the user, with the HTTP status to return."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class SignupData:
    """The fields of a sign-up request."""

    business_name: str
    email: str
    password: str


def normalize_email(email: str) -> str:
    """Trim and lower-case an email address, so lookups match however it was typed."""
    return (email or "").strip().lower()


def _aware(value: datetime) -> datetime:
    # SQLite returns naive datetimes; treat them as UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def validate_signup(data: SignupData) -> SignupData:
    """Return cleaned sign-up data, or raise AuthError naming the first problem."""
    name = (data.business_name or "").strip()
    email = normalize_email(data.email)
    password = data.password or ""
    if not name:
        raise AuthError("Enter your business name.")
    if len(name) > 200:
        raise AuthError("Business name must be 200 characters or fewer.")
    if not EMAIL_RE.match(email) or len(email) > 320:
        raise AuthError("Enter a valid email address.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")
    return SignupData(business_name=name, email=email, password=password)


def sign_up(db: Session, data: SignupData) -> AdminUser:
    """Create the business and its owner. Raises AuthError (409) if the email is taken."""
    data = validate_signup(data)
    if db.scalar(select(AdminUser.id).where(AdminUser.email == data.email)):
        raise AuthError("An account with this email already exists. Sign in instead.", 409)
    business = Business(name=data.business_name)
    user = AdminUser(email=data.email, password_hash=hash_password(data.password), business=business)
    db.add_all([business, user])
    db.commit()
    db.refresh(user)
    return user


def authenticate(db: Session, email: str, password: str) -> AdminUser:
    """Return the user for correct credentials. The error never says which field was wrong."""
    password = password or ""
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(INVALID_CREDENTIALS, 401)
    user = db.scalar(select(AdminUser).where(AdminUser.email == normalize_email(email)))
    # verify_password runs a full hash check even for unknown emails, to avoid a timing hint.
    if not verify_password(user.password_hash if user else None, password) or user is None:
        raise AuthError(INVALID_CREDENTIALS, 401)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.commit()
    return user


def create_session(db: Session, user: AdminUser, secret: str, ttl_hours: int) -> str:
    """Store a new session for `user` and return the token to put in the cookie."""
    token = new_session_token()
    db.add(
        AdminSession(
            token_hash=hash_session_token(token, secret),
            user_id=user.id,
            expires_at=utcnow() + timedelta(hours=ttl_hours),
        )
    )
    db.commit()
    return token


def user_for_token(db: Session, token: str | None, secret: str) -> AdminUser | None:
    """The user signed in with `token`, or None. Deletes the session if it has expired."""
    if not token:
        return None
    session = db.scalar(
        select(AdminSession).where(AdminSession.token_hash == hash_session_token(token, secret))
    )
    if session is None:
        return None
    if _aware(session.expires_at) <= utcnow():
        db.delete(session)
        db.commit()
        return None
    return session.user


def end_session(db: Session, token: str | None, secret: str) -> None:
    """Delete the session for `token`, so the cookie stops working."""
    if not token:
        return
    db.execute(
        delete(AdminSession).where(AdminSession.token_hash == hash_session_token(token, secret))
    )
    db.commit()
