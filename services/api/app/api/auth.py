"""Authentication for the /v1 read API: who is calling, and for which business.

Purpose:
    Every /v1 route is scoped to one business. Internal callers (the admin backend, which checks
    its own sign-in session first, and later the chatbot) authenticate with a service key from
    API_SERVICE_KEYS and name the business they act for in X-Business-Id. The admin's WIZ-2
    sessions are opaque cookies stored by the admin app, so the API doesn't read them itself.
    A user JWT can be added later as another way to produce a Caller, without changing the
    routes that use it.

How it is used:
    Routes take `caller: Annotated[Caller, Depends(require_caller)]` and pass caller.business_id
    to every query. Requests without a valid key, or without X-Business-Id, get 401 with a
    WWW-Authenticate: Bearer header. UNAUTHORIZED is the `responses=` entry for those routes.
    Tested in tests/test_conversations_api.py and tests/api/test_conversations.py.

Contents:
    Caller: the authenticated caller's business.
    UNAUTHORIZED: the OpenAPI description of the 401 response.
    require_caller(...): the FastAPI dependency that checks the key and returns a Caller.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings
from app.models.messaging import BUSINESS_ID_LENGTH

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="ServiceKey",
    description="A key from API_SERVICE_KEYS. Send X-Business-Id with it.",
)

UNAUTHORIZED: dict[int | str, dict[str, Any]] = {
    401: {"description": "Missing or invalid service key, or no X-Business-Id."}
}


@dataclass(frozen=True)
class Caller:
    """An authenticated caller, acting for one business."""

    business_id: str


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


def _key_is_valid(keys: list[str], presented: str) -> bool:
    # Compare against every key, so the time taken doesn't say which one nearly matched.
    matched = False
    for key in keys:
        matched |= hmac.compare_digest(key.encode(), presented.encode())
    return matched


async def require_caller(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
    x_business_id: Annotated[
        str | None,
        Header(
            max_length=BUSINESS_ID_LENGTH,
            description="The business the caller acts for. Required with a service key.",
        ),
    ] = None,
) -> Caller:
    """Check the bearer service key and return the business it acts for, or raise 401."""
    settings: Settings = request.app.state.settings
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized("Not authenticated")
    if not _key_is_valid(settings.service_keys, credentials.credentials):
        raise _unauthorized("Invalid service key")
    business_id = (x_business_id or "").strip()
    if not business_id:
        raise _unauthorized("X-Business-Id is required")
    return Caller(business_id=business_id)
