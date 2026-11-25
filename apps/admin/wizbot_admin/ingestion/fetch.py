"""Fetching a knowledge URL safely, with guards against server-side request forgery (WIZ-5).

Purpose:
    An admin can add any web address, and the server fetches it. Without guards that would let
    someone make the server read internal services (the cloud metadata endpoint at
    169.254.169.254, the database, localhost admin ports). So every fetch, and every redirect:
    - must be http or https on port 80 or 443, with no user name or password;
    - resolves the host once, and refuses it if ANY address it resolves to is not a public
      (globally routable) address: private, loopback, link-local, carrier-grade NAT, multicast,
      reserved, unspecified, and IPv4 addresses hidden in IPv6 (mapped, 6to4, NAT64) are all
      refused;
    - connects to the address that was checked (the URL's host is swapped for the IP, with the
      Host header and TLS server name kept), so DNS can't answer differently on connect
      (DNS rebinding);
    - ignores proxy environment variables, follows at most 5 redirects (each checked the same
      way), stops after KNOWLEDGE_URL_MAX_MB, and times out.

How it is used:
    ingestion.pipeline.IngestionPipeline calls UrlFetcher(...).fetch(url) and passes the
    result to ingestion.extract.extract_fetched. Tests pass `resolver=` (a fake DNS) and
    `transport=` (an httpx.MockTransport).

Contents:
    FetchError: the URL was refused or couldn't be fetched (message is shown to the admin).
    Fetched: the final URL, content type and body.
    is_public_address(ip): the address check.
    UrlFetcher: the guarded fetcher.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

ALLOWED_PORTS = {"http": 80, "https": 443}
MAX_REDIRECTS = 5
# Content types we can extract text from.
ACCEPTED_TYPES = {
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
USER_AGENT = "WizBot-KnowledgeFetcher/1.0"

Resolver = Callable[[str, int], list[str]]

# IPv6 ranges that carry an IPv4 address, whose embedded address is checked too.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class FetchError(RuntimeError):
    """The URL was refused or couldn't be fetched. `message` is shown on the item."""

    def __init__(self, message: str):
        """Keep the admin-facing message."""
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Fetched:
    """A fetched page or file: where it ended up, its content type and its bytes."""

    url: str
    content_type: str
    charset: str | None
    body: bytes


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public_address(address: str) -> bool:
    """True only for a globally routable unicast address (and any IPv4 it embeds)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_ipv4(ip)
        if inner is not None and not is_public_address(str(inner)):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def system_resolver(host: str, port: int) -> list[str]:
    """Every address the system resolver gives for host:port."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise FetchError(f"Couldn't find {host}. Check the address.") from exc
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class UrlFetcher:
    """Fetches one URL with the guards described in this module's docstring."""

    def __init__(
        self,
        max_bytes: int = 5 * 1024 * 1024,
        timeout: float = 15.0,
        *,
        resolver: Resolver = system_resolver,
        transport: httpx.BaseTransport | None = None,
    ):
        """`max_bytes` caps the body; `timeout` applies to connect, each read and the pool."""
        self.max_bytes = max_bytes
        self.timeout = timeout
        self._resolver = resolver
        self._transport = transport

    def _check(self, url: str) -> tuple[httpx.URL, str, str]:
        """(URL to request at the checked IP, original host, Host header) or FetchError."""
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError as exc:
            raise FetchError("That web address isn't valid.") from exc
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_PORTS or not host:
            raise FetchError("Only http:// and https:// web addresses can be added.")
        if parts.username or parts.password:
            raise FetchError("Leave the user name and password out of the address.")
        default_port = ALLOWED_PORTS[scheme]
        if port not in (None, default_port):
            raise FetchError(f"Only the standard port ({default_port}) can be used for {scheme}.")
        host = host.rstrip(".").lower()
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            addresses = self._resolver(host, default_port)
        else:
            addresses = [str(literal)]
        if not addresses:
            raise FetchError(f"Couldn't find {host}. Check the address.")
        if not all(is_public_address(a) for a in addresses):
            raise FetchError("That address points to a private or internal network.")
        ip = addresses[0]
        netloc = f"[{ip}]" if ":" in ip else ip
        target = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
        return httpx.URL(target), host, host

    def fetch(self, url: str) -> Fetched:
        """GET `url` (following checked redirects) and return its body, or raise FetchError."""
        with httpx.Client(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,  # never send this through a proxy that would resolve the name
            timeout=self.timeout,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,text/plain,application/pdf,*/*;q=0.5",
            },
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                target, host, host_header = self._check(url)
                request = client.build_request(
                    "GET",
                    target,
                    headers={"Host": host_header},
                    # TLS checks the certificate against the real host name, not the IP.
                    extensions={"sni_hostname": host},
                )
                try:
                    resp = client.send(request, stream=True)
                except httpx.TimeoutException as exc:
                    raise FetchError("The web page took too long to respond.") from exc
                except httpx.HTTPError as exc:
                    raise FetchError("Couldn't connect to the web page.") from exc
                try:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise FetchError("The web page redirected without saying where.")
                        url = urljoin(url, location)
                        continue
                    return self._read(url, resp)
                finally:
                    resp.close()
        raise FetchError("The web page redirected too many times.")

    def _read(self, url: str, resp: httpx.Response) -> Fetched:
        if resp.status_code != 200:
            raise FetchError(f"The web page returned an error ({resp.status_code}).")
        raw_type = resp.headers.get("content-type", "")
        content_type = raw_type.split(";", 1)[0].strip().lower() or "text/html"
        if content_type not in ACCEPTED_TYPES:
            raise FetchError(
                f"That address returns {content_type}, which can't be read. "
                "Add web pages, PDFs, Word documents or plain text."
            )
        declared = resp.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            raise FetchError(self._too_big())
        body = bytearray()
        try:
            for part in resp.iter_bytes():
                body.extend(part)
                if len(body) > self.max_bytes:
                    raise FetchError(self._too_big())
        except httpx.TimeoutException as exc:
            raise FetchError("The web page took too long to respond.") from exc
        except httpx.HTTPError as exc:
            raise FetchError("The web page stopped responding part way.") from exc
        charset = resp.charset_encoding
        return Fetched(url, content_type, charset, bytes(body))

    def _too_big(self) -> str:
        return f"The web page is larger than the {self.max_bytes / 1024 / 1024:g} MB limit."
