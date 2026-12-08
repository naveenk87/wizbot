"""Downloading inbound WhatsApp media and keeping it in storage (WIZ-10).

Purpose:
    An image, audio, video, document or sticker message only carries a media ID. To get the
    file, GET {graph}/{version}/{media_id} with the business's access token returns a
    short-lived URL (about five minutes) with the MIME type, size and SHA-256, and a GET of that
    URL with the same token returns the bytes. The file goes to a MediaStorage (a local folder
    in development, an S3-compatible bucket otherwise) and its media row is marked stored. The
    media row is written with the message, so the message is never lost: a download that keeps
    failing is retried a limited number of times, then the row is marked failed with the
    attempts and the last error.

How it is used:
    The lifespan in app.main builds a MediaDownloader from settings (storage_from_settings,
    SettingsAccessTokenProvider, a GraphMediaClient on make_http_client()) and passes it to
    MessageStore, which calls fetch_for_message() after committing a media message. WIZ-3
    replaces SettingsAccessTokenProvider with per-business tokens. Tested in tests/test_media.py
    and tests/api/test_status_and_media.py, with the Graph API faked by tests/support/graph.py.

Contents:
    MediaDownloadError: a failed attempt, with whether a retry could help.
    AccessTokenProvider, SettingsAccessTokenProvider: the business's Graph API token.
    MediaInfo, DownloadedMedia, GraphMediaClient: the two Graph API calls.
    MediaStorage, LocalMediaStorage, S3MediaStorage, storage_from_settings(): where files go;
    LocalMediaStorage.path_for and S3MediaStorage.presigned_url serve them back (WIZ-11);
    delete() removes one for RESET CHAT (WIZ-50).
    media_key(media, mime_type, now): the storage key, business/yyyy/mm/<id><ext>.
    MediaDownloader: downloads a media row's file with retries and records the outcome.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.messaging import Media, MediaStatus

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

# Graph API statuses worth another try: rate limiting and server-side errors.
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]")


class MediaDownloadError(Exception):
    """A download attempt failed. `retryable` says whether trying again could help."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


# --- Access tokens -------------------------------------------------------------------------------


class AccessTokenProvider(Protocol):
    """Gives the Graph API access token for a business, or None if it has none."""

    async def token_for(self, business_id: str) -> str | None: ...


@dataclass(frozen=True)
class SettingsAccessTokenProvider:
    """The one WHATSAPP_ACCESS_TOKEN for every business, until connecting WhatsApp (WIZ-3) stores
    a token per business and swaps in a database-backed provider."""

    token: str

    async def token_for(self, business_id: str) -> str | None:
        return self.token or None


# --- Graph API ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MediaInfo:
    """What the Graph API's media lookup returns: the download URL and the file's details."""

    url: str
    mime_type: str | None
    sha256: str | None
    file_size: int | None


@dataclass(frozen=True)
class DownloadedMedia:
    """A downloaded file, with its lookup details and hex SHA-256."""

    info: MediaInfo
    content: bytes
    sha256: str


class GraphMediaClient:
    """The two Graph API calls that fetch a media file."""

    def __init__(
        self, http: httpx.AsyncClient, *, base_url: str, api_version: str, max_bytes: int
    ) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.max_bytes = max_bytes

    async def fetch_info(self, media_id: str, token: str) -> MediaInfo:
        url = f"{self.base_url}/{self.api_version}/{quote(media_id, safe='')}"
        response = await self._send("GET", url, token, what="media lookup")
        try:
            body = response.json()
            media_url = body["url"]
        except (ValueError, KeyError, TypeError) as exc:
            raise MediaDownloadError("media lookup returned no url", retryable=False) from exc
        if not isinstance(media_url, str) or not media_url.startswith("https://"):
            raise MediaDownloadError("media lookup returned an invalid url", retryable=False)
        mime_type, sha256, file_size = (body.get(k) for k in ("mime_type", "sha256", "file_size"))
        return MediaInfo(
            url=media_url,
            mime_type=mime_type if isinstance(mime_type, str) else None,
            sha256=sha256 if isinstance(sha256, str) else None,
            file_size=int(file_size) if str(file_size).isdigit() else None,
        )

    async def download(self, media_id: str, token: str) -> DownloadedMedia:
        info = await self.fetch_info(media_id, token)
        if info.file_size is not None and info.file_size > self.max_bytes:
            raise MediaDownloadError(
                f"media is {info.file_size} bytes, over the {self.max_bytes} byte limit",
                retryable=False,
            )
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        size = 0
        try:
            async with self.http.stream(
                "GET", info.url, headers=_auth(token), follow_redirects=True
            ) as response:
                _raise_for_status(response, what="media download")
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise MediaDownloadError(
                            f"media is over the {self.max_bytes} byte limit", retryable=False
                        )
                    digest.update(chunk)
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise MediaDownloadError(
                f"media download failed: {type(exc).__name__}", retryable=True
            ) from exc

        sha256 = digest.hexdigest()
        # The Graph API reports the hex SHA-256 of the file; a mismatch means a broken download.
        reported = (info.sha256 or "").lower()
        if re.fullmatch(r"[0-9a-f]{64}", reported) and reported != sha256:
            raise MediaDownloadError("downloaded media failed its SHA-256 check", retryable=True)
        return DownloadedMedia(info=info, content=b"".join(chunks), sha256=sha256)

    async def _send(self, method: str, url: str, token: str, *, what: str) -> httpx.Response:
        try:
            response = await self.http.request(method, url, headers=_auth(token))
        except httpx.HTTPError as exc:
            raise MediaDownloadError(
                f"{what} failed: {type(exc).__name__}", retryable=True
            ) from exc
        _raise_for_status(response, what=what)
        return response


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _raise_for_status(response: httpx.Response, *, what: str) -> None:
    if response.status_code < 400:
        return
    raise MediaDownloadError(
        f"{what} returned HTTP {response.status_code}",
        retryable=response.status_code in RETRYABLE_STATUS_CODES,
    )


# --- Storage ------------------------------------------------------------------------------------


class MediaStorage(Protocol):
    """Somewhere to keep media files; `backend` names it in the media row."""

    backend: str

    async def save(self, key: str, content: bytes, content_type: str | None) -> str:
        """Store the file under key and return its storage path."""
        ...

    async def delete(self, storage_path: str) -> None:
        """Remove a stored file (RESET CHAT, WIZ-50). A missing file is not an error."""
        ...


class LocalMediaStorage:
    """Files under a local folder (development). The storage path is relative to that folder."""

    backend = "local"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    async def save(self, key: str, content: bytes, content_type: str | None) -> str:
        await asyncio.to_thread(self._write, key, content)
        return key

    async def delete(self, storage_path: str) -> None:
        path = self.path_for(storage_path)
        await asyncio.to_thread(path.unlink, missing_ok=True)

    def path_for(self, storage_path: str) -> Path:
        """The file a storage path names. Raises ValueError if it would leave the folder."""
        path = (self.root / storage_path).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"media path escapes the storage folder: {storage_path!r}")
        return path

    def _write(self, key: str, content: bytes) -> None:
        path = self.path_for(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temporary file and rename it, so a crash never leaves half a file in place.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


class S3MediaStorage:
    """An S3 or S3-compatible bucket. The storage path is s3://bucket/key."""

    backend = "s3"

    def __init__(self, client: S3Client, bucket: str, prefix: str = "") -> None:
        self.client = client
        self.bucket = bucket
        self.prefix = prefix

    async def save(self, key: str, content: bytes, content_type: str | None) -> str:
        object_key = f"{self.prefix}{key}"
        extra: dict[str, Any] = {"ContentType": content_type} if content_type else {}
        await asyncio.to_thread(
            self.client.put_object, Bucket=self.bucket, Key=object_key, Body=content, **extra
        )
        return f"s3://{self.bucket}/{object_key}"

    async def delete(self, storage_path: str) -> None:
        prefix = f"s3://{self.bucket}/"
        if not storage_path.startswith(prefix):
            raise ValueError(f"media path is not in bucket {self.bucket!r}: {storage_path!r}")
        await asyncio.to_thread(
            self.client.delete_object, Bucket=self.bucket, Key=storage_path[len(prefix) :]
        )

    async def presigned_url(
        self, storage_path: str, expires_in: int, *, filename: str | None = None
    ) -> str:
        """A presigned GET URL for a stored s3://bucket/key path, valid for expires_in seconds."""
        prefix = f"s3://{self.bucket}/"
        if not storage_path.startswith(prefix):
            raise ValueError(f"media path is not in bucket {self.bucket!r}: {storage_path!r}")
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": storage_path[len(prefix) :]}
        if filename:
            params["ResponseContentDisposition"] = f"inline; filename*=UTF-8''{quote(filename)}"
        return await asyncio.to_thread(
            self.client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
        )


def storage_from_settings(settings: Settings) -> MediaStorage:
    """The MediaStorage MEDIA_STORAGE_BACKEND selects, configured from the MEDIA_* settings."""
    if settings.media_storage_backend == "s3":
        if not settings.media_s3_bucket:
            raise ValueError("MEDIA_STORAGE_BACKEND=s3 needs MEDIA_S3_BUCKET")
        import boto3

        client = boto3.client(
            "s3",
            region_name=settings.media_s3_region or None,
            endpoint_url=settings.media_s3_endpoint_url or None,
        )
        return S3MediaStorage(client, settings.media_s3_bucket, settings.media_s3_prefix)
    return LocalMediaStorage(settings.media_local_dir)


def media_key(media: Media, mime_type: str | None, now: datetime) -> str:
    """business/yyyy/mm/<media row id><ext>, e.g. shop/2026/11/3f0c….jpg."""
    business = _SAFE_SEGMENT.sub("_", media.business_id) or "_"
    extension = (
        mimetypes.guess_extension(mime_type.split(";")[0].strip()) if mime_type else None
    ) or ""
    return f"{business}/{now:%Y/%m}/{media.id}{extension}"


# --- Downloader ---------------------------------------------------------------------------------


class MediaDownloader:
    """Downloads a pending media row's file, with limited retries, and records the outcome."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        graph: GraphMediaClient,
        storage: MediaStorage,
        tokens: AccessTokenProvider,
        attempts: int = 3,
        backoff_seconds: float = 1.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.graph = graph
        self.storage = storage
        self.tokens = tokens
        self.attempts = max(1, attempts)
        self.backoff_seconds = backoff_seconds

    async def fetch_for_message(self, message_id: uuid.UUID) -> MediaStatus | None:
        """Download the media of one message. Returns the media's status afterwards, or None if
        the message has no media row."""
        async with self.sessionmaker() as session:
            media = await session.scalar(select(Media).where(Media.message_id == message_id))
        if media is None:
            return None
        return await self.fetch(media)

    async def fetch(self, media: Media) -> MediaStatus:
        if media.status == MediaStatus.STORED:
            return MediaStatus.STORED
        log_extra = {
            "business_id": media.business_id,
            "media_id": str(media.id),
            "wa_media_id": media.wa_media_id,
        }
        token = await self.tokens.token_for(media.business_id)
        if not token:
            await self._failed(media, attempts=0, error="no WhatsApp access token for business")
            logger.warning("whatsapp media not downloaded: no access token", extra=log_extra)
            return MediaStatus.FAILED

        error = "not attempted"
        attempt = 0
        for attempt in range(1, self.attempts + 1):
            try:
                downloaded = await self.graph.download(media.wa_media_id, token)
                mime_type = downloaded.info.mime_type or media.mime_type
                now = datetime.now(UTC)
                path = await self.storage.save(
                    media_key(media, mime_type, now), downloaded.content, mime_type
                )
            except MediaDownloadError as exc:
                error = str(exc)
                retryable = exc.retryable
            except Exception as exc:  # storage errors: S3 hiccups, a full disk...
                error = f"storing media failed: {type(exc).__name__}: {exc}"
                retryable = True
            else:
                await self._stored(media, downloaded, mime_type, path, attempt, now)
                logger.info(
                    "whatsapp media stored",
                    extra={**log_extra, "size_bytes": len(downloaded.content), "attempts": attempt},
                )
                return MediaStatus.STORED

            logger.warning(
                "whatsapp media download attempt failed",
                extra={**log_extra, "attempt": attempt, "error": error, "retryable": retryable},
            )
            if not retryable:
                break
            if attempt < self.attempts and self.backoff_seconds > 0:
                await asyncio.sleep(self.backoff_seconds * 2 ** (attempt - 1))

        await self._failed(media, attempts=attempt, error=error)
        logger.error(
            "whatsapp media download failed",
            extra={**log_extra, "attempts": attempt, "error": error},
        )
        return MediaStatus.FAILED

    async def _stored(
        self,
        media: Media,
        downloaded: DownloadedMedia,
        mime_type: str | None,
        path: str,
        attempts: int,
        now: datetime,
    ) -> None:
        await self._update(
            media,
            status=MediaStatus.STORED,
            mime_type=mime_type,
            size_bytes=len(downloaded.content),
            sha256=downloaded.sha256,
            storage_backend=self.storage.backend,
            storage_path=path,
            attempts=media.attempts + attempts,
            last_error=None,
            downloaded_at=now,
        )

    async def _failed(self, media: Media, *, attempts: int, error: str) -> None:
        await self._update(
            media, status=MediaStatus.FAILED, attempts=media.attempts + attempts, last_error=error
        )

    async def _update(self, media: Media, **values: Any) -> None:
        async with self.sessionmaker() as session, session.begin():
            await session.execute(update(Media).where(Media.id == media.id).values(**values))
