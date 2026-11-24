"""Short-lived signed links to stored media files (WIZ-11).

Purpose:
    GET /v1/media/{id} hands out a link a browser can open directly (an <img> src, a download)
    without the caller's service key. Files in S3 get an S3 presigned URL. Local files get a
    link to GET /v1/media/{id}/content whose signature is an HMAC of the media id, its business
    and the expiry time, so it stops working when it expires and can't be pointed at any other
    file, including another business's.

How it is used:
    The lifespan in app.main puts a MediaLinks on app.state.media_links, built with the same
    MediaStorage the downloader writes to. app.api.media calls link_for() and, for local files,
    verify() and local_path(). Tested in tests/test_media_links.py and
    tests/api/test_conversations.py.

Contents:
    MediaUnavailable: the file can't be linked (not downloaded, or in another storage backend).
    MediaLinks: link_for(media), verify(media, expires, signature), local_path(media).
    media_links_from_settings(settings, storage): MediaLinks with MEDIA_URL_* settings.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from app.config import Settings
from app.models.messaging import Media, MediaStatus
from app.services.media import LocalMediaStorage, MediaStorage, S3MediaStorage

logger = logging.getLogger(__name__)


class MediaUnavailable(Exception):
    """The media row has no file that can be linked to."""


class MediaLinks:
    """Makes and checks signed media links."""

    def __init__(
        self,
        storage: MediaStorage,
        *,
        secret: str,
        ttl_seconds: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.storage = storage
        self._secret = secret.encode()
        self.ttl_seconds = ttl_seconds
        self.clock = clock

    def _signature(self, media: Media, expires: int) -> str:
        message = f"{media.id}:{media.business_id}:{expires}".encode()
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    async def link_for(self, media: Media) -> tuple[str, datetime]:
        """A URL for the media file and when it expires. Raises MediaUnavailable."""
        if media.status != MediaStatus.STORED or not media.storage_path:
            raise MediaUnavailable(f"media is {media.status.value}, not stored")
        if media.storage_backend != self.storage.backend:
            raise MediaUnavailable(f"media is in {media.storage_backend} storage")
        expires = int(self.clock()) + self.ttl_seconds
        expires_at = datetime.fromtimestamp(expires, UTC)
        if isinstance(self.storage, S3MediaStorage):
            url = await self.storage.presigned_url(
                media.storage_path, self.ttl_seconds, filename=media.filename
            )
            return url, expires_at
        query = urlencode({"expires": expires, "signature": self._signature(media, expires)})
        return f"/v1/media/{media.id}/content?{query}", expires_at

    def verify(self, media: Media, expires: int, signature: str) -> bool:
        """Whether a local content link for this media row is genuine and not yet expired."""
        if expires < self.clock():
            return False
        return hmac.compare_digest(self._signature(media, expires), signature)

    def local_path(self, media: Media) -> Path:
        """The local file of a stored media row. Raises MediaUnavailable."""
        if (
            not isinstance(self.storage, LocalMediaStorage)
            or media.storage_backend != self.storage.backend
            or media.status != MediaStatus.STORED
            or not media.storage_path
        ):
            raise MediaUnavailable("media is not a stored local file")
        try:
            path = self.storage.path_for(media.storage_path)
        except ValueError as exc:
            raise MediaUnavailable(str(exc)) from exc
        if not path.is_file():
            raise MediaUnavailable("media file is missing from storage")
        return path


def media_links_from_settings(settings: Settings, storage: MediaStorage) -> MediaLinks:
    """MediaLinks signing with MEDIA_URL_SECRET (or a random per-process secret if unset)."""
    secret = settings.media_url_secret
    if not secret:
        if settings.media_storage_backend == "local":
            logger.warning(
                "MEDIA_URL_SECRET is not set: media links use a random secret and stop working "
                "when the API restarts"
            )
        secret = secrets.token_urlsafe(32)
    return MediaLinks(storage, secret=secret, ttl_seconds=settings.media_url_ttl_seconds)
