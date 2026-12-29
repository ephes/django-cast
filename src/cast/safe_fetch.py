"""Bounded HTTP responses, explicit redirects and streamed uploads for the Voxhelm client."""

from __future__ import annotations

from http.client import HTTPConnection, HTTPSConnection
from ssl import SSLEOFError
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen

if TYPE_CHECKING:
    from http.client import HTTPMessage, HTTPResponse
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


class ResponseTooLarge(Exception):
    """A response exceeded its configured byte cap."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(f"Response exceeded the maximum size of {max_bytes} bytes.")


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


class EarlyAnswerMixin(HTTPConnection):
    """Ask for the answer of a server that hung up before it had the whole body.

    A server that refuses a large upload answers at once, for example with 413, and closes.
    """

    established = False

    def connect(self) -> None:
        super().connect()
        self.established = True

    def request(self, *args: Any, **kwargs: Any) -> None:
        try:
            super().request(*args, **kwargs)
        except (BrokenPipeError, ConnectionResetError, SSLEOFError):
            if not self.established:
                raise


class EarlyAnswerHTTPConnection(EarlyAnswerMixin):
    pass


class EarlyAnswerHTTPSConnection(EarlyAnswerMixin, HTTPSConnection):
    pass


class UploadHTTPHandler(HTTPHandler):
    def http_open(self, req: Request) -> HTTPResponse:
        return self.do_open(EarlyAnswerHTTPConnection, req)


class UploadHTTPSHandler(HTTPSHandler):
    def https_open(self, req: Request) -> HTTPResponse:
        return self.do_open(EarlyAnswerHTTPSConnection, req)


def open_upload(request: Request, *, timeout: float) -> ReadableResponse:
    """Send a request with a large body. ``timeout`` limits each wait, not the whole transfer."""
    return build_opener(NoRedirectHandler, UploadHTTPHandler, UploadHTTPSHandler).open(request, timeout=timeout)


def open_url(request: Request, *, timeout: float, follow_redirects: bool = True) -> ReadableResponse:
    """Open a request with explicit redirect behavior."""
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
