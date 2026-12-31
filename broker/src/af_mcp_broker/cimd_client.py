"""Broker-side CIMD (Client ID Metadata Document) client resolution (issue #140).

The broker already *advertises* its own CIMD document at ``/.well-known/cimd``
(api/wellknown.py) so backend OAuth 2.1 authorization servers can identify it
without Dynamic Client Registration. This module is the mirror image: the
broker's own ``/v1/oauth/authorize`` (api/mcp_oauth.py) acts as an
authorization server for MCP clients, and those clients register the same
way -- ``client_id`` is an ``https://`` URL the broker dereferences at
authorize time, per ``draft-ietf-oauth-client-id-metadata-document``. There
is no ``/register`` endpoint and no per-client database, mirroring
rucio-mcp's in-house reference implementation
(``rucio_mcp/auth/cimd.py``) -- same self-reference check, same SSRF guard,
same port-agnostic loopback redirect_uri matching for native/CLI clients that
bind an ephemeral port at runtime (RFC 8252 §7.3).

The fetch is hardened against the URL being attacker-chosen: the host is
resolved once, every address it resolves to must be public, and the
connection goes to that checked address with the original host kept for TLS
SNI, certificate verification and ``Host`` -- so a DNS answer that changes
between the check and the connect cannot redirect the fetch. The body is
streamed and abandoned past 64 KB, and ``CimdResolver`` caches a resolved
document for five minutes per ``client_id``.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx2
import structlog

from af_mcp_broker.errors import BrokerError

log = structlog.get_logger(__name__)

# Guards for the server-side fetch of an attacker-influenceable URL.
_MAX_DOC_BYTES = 64 * 1024
_FETCH_TIMEOUT = 10.0

# How long a resolved document is reused before it is fetched again, and the
# most documents kept at once (the oldest is dropped past it).
_CACHE_TTL_SECONDS = 300.0
_CACHE_MAX_ENTRIES = 1024

# socket.getaddrinfo-compatible resolver; injectable so SSRF checks are
# testable without real DNS. The result may be a plain list (sync test
# resolver) or an awaitable (the default asyncio loop.getaddrinfo);
# assert_safe_url handles both.
Resolver = Callable[..., Any]

_LOOPBACK_HOSTS = frozenset({"localhost"})


class CimdError(BrokerError):
    """Raised when an MCP client's CIMD ``client_id`` URL or document is invalid or unsafe."""


@dataclass(frozen=True)
class CimdClient:
    """The subset of a fetched CIMD document ``/v1/oauth/authorize`` needs."""

    client_id: str
    redirect_uris: list[str]
    # None when the document has no client_name -- used as the default PAT
    # name at bootstrap (see api/mcp_oauth.py); "" would look like a
    # deliberately blank name rather than "absent".
    client_name: str | None


def is_loopback_host(host: str | None) -> bool:
    if host is None:
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_allowed_client(client_id: str, allowed: list[str]) -> bool:
    """Return whether *client_id* may start the MCP OAuth flow: any client when *allowed* is empty, else only an exact match.

    Exact string comparison, no normalisation: a client_id URL is the
    client's identity, so a trailing slash or a query names another client.
    """
    return not allowed or client_id in allowed


def redirect_uri_matches(requested: str, declared: str) -> bool:
    """Return True if *requested* matches *declared*, ignoring the port for loopback.

    Exact string equality always matches. For loopback / ``localhost``
    redirect URIs the port is ignored (RFC 8252 §7.3): native/CLI MCP clients
    bind an ephemeral loopback port at runtime, so the document can only ever
    declare a fixed placeholder. Host identity, scheme, and path must still
    match.
    """
    if requested == declared:
        return True
    rp = urlparse(requested)
    dp = urlparse(declared)
    if not (is_loopback_host(rp.hostname) and is_loopback_host(dp.hostname)):
        return False
    return rp.scheme == dp.scheme and rp.hostname == dp.hostname and rp.path == dp.path


def _ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def assert_safe_url(
    client_id_url: str, *, resolver: Resolver | None = None
) -> str:
    """Return the address to fetch *client_id_url* from, or raise :class:`CimdError` if it is not safe to fetch server-side.

    The broker dereferences a URL the client controls, so this is the SSRF
    guard: requires ``https``, and rejects hosts that are -- or resolve to --
    private, loopback, link-local, multicast, reserved, or unspecified
    addresses. The returned address is the one the check passed: the fetch
    connects to it rather than resolving the host a second time.

    DNS resolution is offloaded to the event loop's resolver
    (``loop.getaddrinfo``) so a blackholed nameserver cannot stall the event
    loop for the OS resolver timeout. Tests inject a synchronous *resolver*.
    """
    parsed = urlparse(client_id_url)
    if parsed.scheme != "https":
        msg = "CIMD client_id must be an https URL"
        raise CimdError(msg)
    host = parsed.hostname
    if not host:
        msg = "CIMD client_id URL has no host"
        raise CimdError(msg)

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _ip_blocked(literal):
            msg = f"CIMD client_id host {host} is not a public address"
            raise CimdError(msg)
        return host

    if resolver is None:
        resolver = asyncio.get_running_loop().getaddrinfo
    try:
        result = resolver(host, parsed.port or 443, type=socket.SOCK_STREAM)
        infos = await result if inspect.isawaitable(result) else result
    except socket.gaierror as exc:
        msg = f"cannot resolve CIMD host {host}: {exc}"
        raise CimdError(msg) from exc
    addresses = [str(info[4][0]) for info in infos]
    if not addresses:
        msg = f"cannot resolve CIMD host {host}: no addresses"
        raise CimdError(msg)
    for addr in addresses:
        if _ip_blocked(ipaddress.ip_address(addr)):
            msg = f"CIMD host {host} resolves to non-public address {addr}"
            raise CimdError(msg)
    return addresses[0]


def _pinned_request(
    client_id_url: str, address: str
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Return the URL, headers and httpx2 extensions that fetch *client_id_url* from *address*.

    The URL names *address* in place of the host; ``Host`` and the TLS
    server name (``sni_hostname``, which httpcore2 also verifies the
    certificate against) keep the original host.
    """
    parsed = urlparse(client_id_url)
    host = parsed.hostname or ""
    ip_host = f"[{address}]" if ":" in address else address
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    host_header = f"{host}:{parsed.port}" if parsed.port else host
    headers = {"Accept": "application/json", "Host": host_header}
    extensions: dict[str, Any] = {"sni_hostname": host}
    return urlunparse(parsed._replace(netloc=netloc)), headers, extensions


async def fetch_client_document(
    client_id_url: str,
    *,
    client: httpx2.AsyncClient,
    address: str,
    # Forwarded to httpx2 as its per-request timeout; no asyncio/anyio
    # cancel scope is involved, so ASYNC109's cancel-scope advice does not apply.
    timeout: float = _FETCH_TIMEOUT,  # noqa: ASYNC109
    max_bytes: int = _MAX_DOC_BYTES,
) -> dict[str, Any]:
    """Fetch and JSON-parse the CIMD document at *client_id_url*, connecting to *address*.

    *address* is what ``assert_safe_url`` checked (see this module's
    docstring). Redirects are not followed by the shared client (see
    wiring/http_client.py) -- a redirect would leave the checked address,
    and the self-reference check in ``build_client_from_document`` assumes
    the document came from the exact requested URL. The body is read in
    chunks and abandoned once it passes *max_bytes*. Raises
    :class:`CimdError` on any network, size, or parse failure.
    """
    url, headers, extensions = _pinned_request(client_id_url, address)
    body = bytearray()
    try:
        async with client.stream(
            "GET", url, headers=headers, extensions=extensions, timeout=timeout
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    msg = "CIMD document too large"
                    raise CimdError(msg)
    except httpx2.HTTPError as exc:
        msg = f"failed to fetch CIMD document: {exc}"
        raise CimdError(msg) from exc

    try:
        parsed = json.loads(body)
    except ValueError as exc:
        msg = f"CIMD document is not valid JSON: {exc}"
        raise CimdError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "CIMD document is not a JSON object"
        raise CimdError(msg)
    return parsed


def build_client_from_document(doc: dict[str, Any], client_id_url: str) -> CimdClient:
    """Build a :class:`CimdClient` from a fetched CIMD document.

    Verifies the document is self-referential (its ``client_id`` equals the
    URL it was served from) and declares at least one ``redirect_uris``
    entry.
    """
    if doc.get("client_id") != client_id_url:
        msg = "CIMD document is not self-referential (client_id mismatch)"
        raise CimdError(msg)
    declared = doc.get("redirect_uris")
    if not declared or not isinstance(declared, list):
        msg = "CIMD document has no redirect_uris"
        raise CimdError(msg)
    if not all(isinstance(u, str) for u in declared):
        msg = "CIMD document redirect_uris must be strings"
        raise CimdError(msg)

    client_name = doc.get("client_name")
    return CimdClient(
        client_id=client_id_url,
        redirect_uris=list(declared),
        client_name=client_name
        if isinstance(client_name, str) and client_name
        else None,
    )


class CimdResolver:
    """Resolves CIMD ``client_id`` URLs to :class:`CimdClient`, caching each success for five minutes.

    *resolver* is the DNS resolver ``assert_safe_url`` uses (injectable for
    tests); *clock* is a monotonic seconds clock. A failed resolution is
    never cached, so a client that fixes its document is seen on the next
    attempt.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        resolver: Resolver | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._resolver = resolver
        self._clock = clock
        self._cache: dict[str, tuple[float, CimdClient]] = {}

    async def resolve(self, client_id: str) -> CimdClient:
        """Validate *client_id* is safe to fetch, dereference it from the checked address, and build its client; raises :class:`CimdError` on any failure."""
        now = self._clock()
        cached = self._cache.get(client_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        address = await assert_safe_url(client_id, resolver=self._resolver)
        doc = await fetch_client_document(
            client_id, client=self._client, address=address
        )
        resolved = build_client_from_document(doc, client_id)
        log.info("cimd.client_resolved", client_id=client_id)
        self._remember(client_id, resolved, now)
        return resolved

    def _remember(self, client_id: str, resolved: CimdClient, now: float) -> None:
        for key in [k for k, (expires, _) in self._cache.items() if expires <= now]:
            del self._cache[key]
        self._cache.pop(client_id, None)
        if len(self._cache) >= _CACHE_MAX_ENTRIES:
            # Insertion order: the first key is the oldest entry.
            del self._cache[next(iter(self._cache))]
        self._cache[client_id] = (now + _CACHE_TTL_SECONDS, resolved)
