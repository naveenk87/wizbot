"""FastAPI dependencies shared by the admin routers.

Purpose:
    Hands route handlers what the auth guard middleware already set up for the request: the
    database session and the signed-in user.

How it is used:
    `db: Session = Depends(get_db)` and `user: AdminUser = Depends(current_user)` in a route.
    Guarded routes always have a user; public routes may see None.

Contents:
    get_db(request): the request's SQLAlchemy session (request.state.db).
    current_user(request): the signed-in AdminUser (request.state.user), or None.
"""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.orm import Session

from .models import AdminUser


def get_db(request: Request) -> Session:
    """The database session the auth guard opened for this request."""
    return request.state.db


def current_user(request: Request) -> AdminUser:
    """The signed-in user the auth guard resolved from the session cookie."""
    return request.state.user
