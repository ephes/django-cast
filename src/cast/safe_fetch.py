"""Bounded HTTP fetch primitives for trusted and future remote importers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
from ipaddress import ip_address
from socket import SOCK_STREAM, create_connection, getaddrinfo, socket
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
    urlopen,
)

if TYPE_CHECKING:
    from http.client import HTTPMessage
    from types import TracebackType
    from typing import IO, Protocol, Self, overload

    class ReadableResponse(Protocol):
        @overload
        def read(self) -> bytes: ...

        @overload
        def read(self, size: int, /) -> bytes: ...

        status: int
        headers: HTTPMessage

        def __enter__(self) -> Self: ...

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> object: ...
else:
    ReadableResponse = Any


class FetchError(Exception):
    """A remote fetch was refused or failed."""


class ResponseTooLarge(FetchError):
    """A response exceeded its configured byte cap."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(f"Response exceeded the maximum size of {max_bytes} bytes.")


@dataclass(frozen=True)
class FetchPolicy:
    """Constrain one remote HTTP fetch."""

    allowed_origins: frozenset[tuple[str, str]] | None
    max_bytes: int
    timeout: float
    max_error_bytes: int = 16 * 1024
    require_complete_response: bool = False
    follow_redirects: bool = False
    block_private_addresses: bool = True

    def __post_init__(self) -> None:
        if self.allowed_origins is not None and self.follow_redirects:
            raise ValueError("Redirects cannot be followed with an origin allowlist.")
        if self.block_private_addresses and self.follow_redirects:
            raise ValueError("Redirects cannot be followed when private-address blocking is enabled.")


class NoRedirectHandler(HTTPRedirectHandler):
    """Prevent urllib from following redirects automatically."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        return None


class _PinnedAddresses:
    """Connect a request's host only to addresses that were resolved and approved before."""

    def __init__(self, hostname: str, addresses: Sequence[str]) -> None:
        self.hostname = hostname
        self.addresses = tuple(addresses)

    def create_connection(
        self, address: tuple[str, int], timeout: Any = None, source_address: tuple[str, int] | None = None
    ) -> socket:
        host, port = address
        if host.lower() != self.hostname or not self.addresses:
            raise OSError("Connection target is not the approved fetch host.")
        last_error: OSError | None = None
        for approved in self.addresses:
            try:
                # A numeric host: create_connection does no further DNS lookup.
                return create_connection((approved, port), timeout, source_address)
            except OSError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    def pin(self, connection: HTTPConnection) -> HTTPConnection:
        # The connection keeps its host for the Host header and, over HTTPS, for
        # SNI and certificate verification; only the socket goes to the address.
        connection._create_connection = self.create_connection  # type: ignore[attr-defined]
        return connection


class _PinnedHTTPHandler(HTTPHandler):
    def __init__(self, pinned: _PinnedAddresses) -> None:
        super().__init__()
        self.pinned = pinned

    def http_open(self, req: Request) -> Any:
        return self.do_open(lambda host, **kwargs: self.pinned.pin(HTTPConnection(host, **kwargs)), req)


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, pinned: _PinnedAddresses) -> None:
        super().__init__()
        self.pinned = pinned

    def https_open(self, req: Request) -> Any:
        return self.do_open(
            lambda host, **kwargs: self.pinned.pin(HTTPSConnection(host, **kwargs)),
            req,
            context=self._context,  # type: ignore[attr-defined]
        )


def open_url(
    request: Request,
    *,
    timeout: float,
    follow_redirects: bool = True,
    pinned_addresses: Sequence[str] | None = None,
) -> ReadableResponse:
    """Open a request with explicit redirect behavior.

    With ``pinned_addresses`` the connection goes directly (never through a
    proxy from the environment) to one of those addresses instead of resolving
    the request host again; redirects are then always refused.
    """
    if pinned_addresses is not None:
        if follow_redirects:
            # A redirect could leave the pinned HTTP(S) handlers (another host or scheme).
            raise ValueError("Pinned fetches cannot follow redirects.")
        pinned = _PinnedAddresses(urlsplit(request.full_url).hostname or "", pinned_addresses)
        opener = build_opener(
            ProxyHandler({}), _PinnedHTTPHandler(pinned), _PinnedHTTPSHandler(pinned), NoRedirectHandler
        )
        return opener.open(request, timeout=timeout)
    if follow_redirects:
        return urlopen(request, timeout=timeout)
    return build_opener(NoRedirectHandler).open(request, timeout=timeout)


def read_response_bytes(response: ReadableResponse, *, max_bytes: int | None = None) -> bytes:
    """Read a response, optionally enforcing a byte cap."""
    if max_bytes is None:
        return response.read()
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ResponseTooLarge(max_bytes)
    return data


def read_http_error_detail(exc: HTTPError, *, max_bytes: int) -> str:
    """Read a bounded HTTP error body for diagnostics."""
    data = exc.read(max_bytes + 1)
    if len(data) > max_bytes:
        data = data[:max_bytes]
        suffix = " [truncated]"
    else:
        suffix = ""
    detail = data.decode("utf-8", errors="replace").strip() or str(exc.reason)
    return f"{detail}{suffix}"


def _require_public_addresses(hostname: str, port: int) -> list[str]:
    """Reject hosts resolving to any private or otherwise non-global address.

    Returns the approved addresses so the connection can be bound to them.
    """
    try:
        addresses = getaddrinfo(hostname, port, type=SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"Fetch URL host could not be resolved: {exc}") from exc
    if not addresses:
        raise FetchError("Fetch URL host did not resolve to an address.")
    approved: list[str] = []
    for *_, sockaddr in addresses:
        address_text = str(sockaddr[0]).partition("%")[0]
        try:
            address = ip_address(address_text)
        except ValueError as exc:
            raise FetchError("Fetch URL host resolved to an invalid address.") from exc
        if not address.is_global or address.is_multicast:
            raise FetchError("Fetch URL host resolved to a private or non-global address.")
        if str(address) not in approved:
            approved.append(str(address))
    return approved


def validate_fetch_url(url: str, *, policy: FetchPolicy) -> None:
    """Admit an HTTP(S) destination before dispatch or external reference use."""
    _admit_fetch_url(url, policy=policy)


def _admit_fetch_url(url: str, *, policy: FetchPolicy) -> list[str] | None:
    """Admit a destination; return its approved addresses when private addresses are blocked."""
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise FetchError("Fetch URL must not include userinfo.")
    origin = (parts.scheme.lower(), parts.netloc.lower())
    if origin[0] not in {"http", "https"} or not origin[1]:
        raise FetchError("Fetch URL must use HTTP or HTTPS.")
    if policy.allowed_origins is not None and origin not in policy.allowed_origins:
        raise FetchError("Fetch URL origin is not allowed.")
    if policy.block_private_addresses:
        if parts.hostname is None:
            raise FetchError("Fetch URL must include a host.")
        try:
            port = parts.port
        except ValueError as exc:
            raise FetchError("Fetch URL has an invalid port.") from exc
        return _require_public_addresses(parts.hostname, port or (443 if parts.scheme.lower() == "https" else 80))
    return None


def fetch_bytes(
    url: str,
    *,
    policy: FetchPolicy,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    data: bytes | None = None,
) -> bytes:
    """Fetch bounded bytes from an allowed HTTP(S) origin."""
    # The connection is bound to the addresses approved here, so a second DNS
    # answer (rebinding) cannot redirect it to a private address.
    pinned_addresses = _admit_fetch_url(url, policy=policy)
    request = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with open_url(
            request,
            timeout=policy.timeout,
            follow_redirects=policy.follow_redirects,
            pinned_addresses=pinned_addresses,
        ) as response:
            if policy.require_complete_response:
                if response.status != 200 or response.headers.get("Content-Range") is not None:
                    raise FetchError("Fetch requires a complete HTTP 200 response.")
            return read_response_bytes(response, max_bytes=policy.max_bytes)
    except HTTPError as exc:
        detail = read_http_error_detail(exc, max_bytes=policy.max_error_bytes)
        raise FetchError(f"Fetch failed with status {exc.code}: {detail}") from exc
    except URLError as exc:
        raise FetchError(f"Fetch failed: {exc.reason}") from exc
