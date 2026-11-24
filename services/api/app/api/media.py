"""Media links: GET /v1/media/{id} and the signed content URL it hands out (WIZ-11).

Purpose:
    Turns a media id from a message (MessageOut.media.id) into a short-lived URL for the file.
    The link route needs the caller's service key and is scoped to its business; the content
    route needs only the link's signature, so a browser can load the file directly, and refuses
    expired or altered links with 403.

How it is used:
    Mounted through app.api.router under the "media" OpenAPI tag. Reads app.state.media_links,
    set by the lifespan in app.main (see app.services.media_links). Tested in
    tests/test_conversations_api.py and tests/api/test_conversations.py.

Contents:
    router: the APIRouter, prefix /v1/media.
    get_media_link(...): GET /v1/media/{media_id}.
    get_media_content(...): GET /v1/media/{media_id}/content?expires=&signature=.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.messaging import Media
from app.schemas.conversations import MediaLink
from app.services.media_links import MediaLinks, MediaUnavailable

router = APIRouter(prefix="/v1/media", tags=["media"])


@router.get(
    "/{media_id}",
    response_model=MediaLink,
    responses={
        **UNAUTHORIZED,
        404: {"description": "No such media for the caller's business."},
        409: {"description": "The file isn't downloaded (still pending, or failed)."},
    },
)
async def get_media_link(
    media_id: uuid.UUID,
    request: Request,
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MediaLink:
    """A short-lived signed URL for a stored media file."""
    media = await session.scalar(
        select(Media).where(Media.business_id == caller.business_id, Media.id == media_id)
    )
    if media is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Media not found")
    links: MediaLinks = request.app.state.media_links
    try:
        url, expires_at = await links.link_for(media)
    except MediaUnavailable as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return MediaLink(
        id=media.id,
        mime_type=media.mime_type,
        filename=media.filename,
        size_bytes=media.size_bytes,
        url=url,
        expires_at=expires_at,
    )


@router.get(
    "/{media_id}/content",
    response_class=FileResponse,
    responses={
        200: {"description": "The file.", "content": {"application/octet-stream": {}}},
        403: {"description": "The link has expired or its signature is wrong."},
        404: {"description": "The file is no longer available."},
    },
)
async def get_media_content(
    media_id: uuid.UUID,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    expires: Annotated[int, Query(description="Expiry, Unix seconds.")],
    signature: Annotated[str, Query(max_length=128)],
) -> FileResponse:
    """The file behind a signed link from GET /v1/media/{id} (local storage only)."""
    links: MediaLinks = request.app.state.media_links
    media = await session.get(Media, media_id)
    if media is None or not links.verify(media, expires, signature):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Link expired or invalid")
    try:
        path = links.local_path(media)
    except MediaUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Media not available") from exc
    return FileResponse(
        path,
        media_type=media.mime_type or "application/octet-stream",
        filename=media.filename,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=60"},
    )
