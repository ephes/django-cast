import io
from socket import SOCK_STREAM
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from cast.safe_fetch import FetchError, FetchPolicy, NoRedirectHandler, ResponseTooLarge, fetch_bytes, open_url


class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def read(self, size: int = -1) -> bytes:
        return self.content if size < 0 else self.content[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def policy(**overrides):
    values = {
        "allowed_origins": frozenset({("https", "media.example")}),
        "max_bytes": 4,
        "max_error_bytes": 4,
        "timeout": 2.5,
        "block_private_addresses": False,
    }
    values.update(overrides)
    return FetchPolicy(**values)


def test_fetch_bytes_refuses_redirect_response(mocker):
    error = HTTPError(
        url="https://media.example/start",
        code=302,
        msg="Found",
        hdrs=None,
        fp=io.BytesIO(b"next"),
    )
    open_url = mocker.patch("cast.safe_fetch.open_url", side_effect=error)

    with pytest.raises(FetchError, match="302: next"):
        fetch_bytes("https://media.example/start", policy=policy())

    assert open_url.call_args.kwargs["follow_redirects"] is False


def test_fetch_bytes_refuses_disallowed_or_non_http_origin(mocker):
    open_url = mocker.patch("cast.safe_fetch.open_url")

    with pytest.raises(FetchError, match="origin is not allowed"):
        fetch_bytes("https://other.example/file", policy=policy())
    with pytest.raises(FetchError, match="HTTP or HTTPS"):
        fetch_bytes("file:///tmp/file", policy=policy(allowed_origins=None))

    open_url.assert_not_called()


def test_fetch_bytes_enforces_response_size_and_forwards_request_options(mocker):
    open_url = mocker.patch("cast.safe_fetch.open_url", return_value=FakeResponse(b"12345"))

    with pytest.raises(ResponseTooLarge, match="4 bytes"):
        fetch_bytes(
            "https://media.example/file",
            policy=policy(allowed_origins=None, follow_redirects=True),
            headers={"Accept": "application/json"},
            method="POST",
            data=b"request",
        )

    request = open_url.call_args.args[0]
    assert request.get_header("Accept") == "application/json"
    assert request.data == b"request"
    assert request.method == "POST"
    assert open_url.call_args.kwargs == {"timeout": 2.5, "follow_redirects": True, "pinned_addresses": None}


def test_fetch_bytes_refuses_redirects_with_origin_allowlist(mocker):
    open_url = mocker.patch("cast.safe_fetch.open_url")

    with pytest.raises(ValueError, match="origin allowlist"):
        policy(follow_redirects=True)

    open_url.assert_not_called()


def test_fetch_policy_refuses_redirects_with_private_address_blocking():
    with pytest.raises(ValueError, match="private-address blocking"):
        policy(allowed_origins=None, follow_redirects=True, block_private_addresses=True)


def test_fetch_bytes_bounds_http_error_detail(mocker):
    error = HTTPError(
        url="https://media.example/file",
        code=500,
        msg="Server Error",
        hdrs=None,
        fp=io.BytesIO(b"abcdef"),
    )
    mocker.patch("cast.safe_fetch.open_url", side_effect=error)

    with pytest.raises(FetchError, match=r"500: abcd \[truncated\]"):
        fetch_bytes("https://media.example/file", policy=policy())


def test_fetch_bytes_wraps_url_error(mocker):
    mocker.patch("cast.safe_fetch.open_url", side_effect=URLError("offline"))

    with pytest.raises(FetchError, match="offline"):
        fetch_bytes("https://media.example/file", policy=policy())


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.1.1",
        "::1",
        "fc00::1",
        "ff02::1",
    ],
)
def test_fetch_bytes_refuses_private_or_non_global_addresses(mocker, address):
    mocker.patch(
        "cast.safe_fetch.getaddrinfo",
        return_value=[(None, None, None, None, (address, 443))],
    )
    open_url = mocker.patch("cast.safe_fetch.open_url")

    with pytest.raises(FetchError, match="private or non-global"):
        fetch_bytes(
            "https://media.example/file",
            policy=policy(block_private_addresses=True),
        )

    open_url.assert_not_called()


def test_fetch_policy_blocks_private_addresses_by_default(mocker):
    mocker.patch(
        "cast.safe_fetch.getaddrinfo",
        return_value=[(None, None, None, None, ("127.0.0.1", 443))],
    )
    default_policy = FetchPolicy(
        allowed_origins=None,
        max_bytes=4,
        timeout=2.5,
    )

    with pytest.raises(FetchError, match="private or non-global"):
        fetch_bytes("https://127.0.0.1/file", policy=default_policy)


@pytest.mark.parametrize("url", ["https://127.0.0.1/file", "https://[::1]/file"])
def test_fetch_bytes_rejects_private_ip_literals_with_real_resolver(url):
    with pytest.raises(FetchError, match="private or non-global"):
        fetch_bytes(url, policy=policy(allowed_origins=None, block_private_addresses=True))


def test_fetch_bytes_allows_only_public_resolved_addresses(mocker):
    getaddrinfo = mocker.patch(
        "cast.safe_fetch.getaddrinfo",
        return_value=[
            (None, None, None, None, ("93.184.216.34", 8443)),
            (None, None, None, None, ("93.184.216.34", 8443)),
            (None, None, None, None, ("2606:2800:220:1:248:1893:25c8:1946%eth0", 8443)),
        ],
    )
    open_url = mocker.patch("cast.safe_fetch.open_url", return_value=FakeResponse(b"ok"))

    result = fetch_bytes(
        "https://media.example:8443/file",
        policy=policy(allowed_origins=None, block_private_addresses=True),
    )

    assert result == b"ok"
    getaddrinfo.assert_called_once_with("media.example", 8443, type=SOCK_STREAM)
    open_url.assert_called_once()
    # Repeated DNS answers give one pin each; a scope suffix is not part of the pin.
    assert open_url.call_args.kwargs["pinned_addresses"] == [
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    ]


@pytest.mark.parametrize(
    ("resolver_result", "message"),
    [
        (OSError("lookup failed"), "could not be resolved"),
        ([], "did not resolve"),
        ([(None, None, None, None, ("invalid", 443))], "invalid address"),
    ],
)
def test_fetch_bytes_refuses_resolution_failures(mocker, resolver_result, message):
    if isinstance(resolver_result, BaseException):
        mocker.patch("cast.safe_fetch.getaddrinfo", side_effect=resolver_result)
    else:
        mocker.patch("cast.safe_fetch.getaddrinfo", return_value=resolver_result)

    with pytest.raises(FetchError, match=message):
        fetch_bytes(
            "https://media.example/file",
            policy=policy(block_private_addresses=True),
        )


def test_fetch_bytes_refuses_invalid_port_before_resolution(mocker):
    getaddrinfo = mocker.patch("cast.safe_fetch.getaddrinfo")

    with pytest.raises(FetchError, match="invalid port"):
        fetch_bytes(
            "https://media.example:invalid/file",
            policy=policy(allowed_origins=None, block_private_addresses=True),
        )

    getaddrinfo.assert_not_called()


def test_fetch_bytes_refuses_missing_hostname_before_resolution(mocker):
    getaddrinfo = mocker.patch("cast.safe_fetch.getaddrinfo")

    with pytest.raises(FetchError, match="include a host"):
        fetch_bytes(
            "https://:443/file",
            policy=policy(allowed_origins=None, block_private_addresses=True),
        )

    getaddrinfo.assert_not_called()


def test_open_url_without_redirects_uses_no_redirect_opener(mocker):
    opener = mocker.Mock()
    opener.open.return_value = FakeResponse(b"ok")
    build_opener = mocker.patch("cast.safe_fetch.build_opener", return_value=opener)
    request = Request("https://media.example/file")

    response = open_url(request, timeout=1.0, follow_redirects=False)

    assert response.read() == b"ok"
    assert build_opener.call_args.args == (NoRedirectHandler,)
    opener.open.assert_called_once_with(request, timeout=1.0)


def test_no_redirect_handler_blocks_redirect():
    handler = NoRedirectHandler()

    assert handler.redirect_request(None, None, 302, "Found", {}, "https://media.example/next") is None


class _OneShotServer:
    """A loopback HTTP server answering one request; it records what it received."""

    def __init__(self) -> None:
        import socket
        import threading

        self.listener = socket.create_server(("127.0.0.1", 0))
        self.request = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        conn, _ = self.listener.accept()
        with conn:
            while b"\r\n\r\n" not in self.request:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                self.request += chunk
            if self.request:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    def connect(self, *args):
        import socket

        return socket.create_connection(self.listener.getsockname(), timeout=5)

    def close(self) -> None:
        self.thread.join(timeout=5)
        self.listener.close()


def _rebinding_resolver(public: str):
    """First lookup answers a public address, every later one a private address."""
    answers = iter([public])

    def resolve(host, port, *args, **kwargs):
        address = next(answers, "::1" if ":" in public else "127.0.0.1")
        return [(None, None, None, None, (address, port))]

    return resolve


@pytest.mark.parametrize("public", ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])
def test_fetch_bytes_connects_to_the_validated_address_after_rebinding(mocker, monkeypatch, public):
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    resolver = mocker.patch("cast.safe_fetch.getaddrinfo", side_effect=_rebinding_resolver(public))
    server = _OneShotServer()
    connected = []

    def fake_create_connection(address, *args):
        connected.append(address)
        return server.connect()

    mocker.patch("cast.safe_fetch.create_connection", side_effect=fake_create_connection)
    try:
        result = fetch_bytes(
            "http://Media.Example:8080/file",
            policy=policy(allowed_origins=None, block_private_addresses=True),
        )
    finally:
        server.close()

    assert result == b"ok"
    assert resolver.call_count == 1
    # The connection goes to the validated address, directly and not through the proxy.
    assert connected == [(public, 8080)]
    assert b"\r\nHost: Media.Example:8080\r\n" in server.request


@pytest.mark.parametrize("public", ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])
def test_fetch_bytes_https_keeps_sni_and_verification_for_pinned_address(mocker, public):
    import ssl

    resolver = mocker.patch("cast.safe_fetch.getaddrinfo", side_effect=_rebinding_resolver(public))
    server = _OneShotServer()
    connected = []
    wrapped = []

    def fake_create_connection(address, *args):
        connected.append(address)
        return server.connect()

    def fake_wrap_socket(context, sock, server_hostname=None, **kwargs):
        wrapped.append((context.check_hostname, context.verify_mode, server_hostname))
        sock.close()
        raise ssl.SSLError("handshake stopped by test")

    mocker.patch("cast.safe_fetch.create_connection", side_effect=fake_create_connection)
    mocker.patch.object(ssl.SSLContext, "wrap_socket", fake_wrap_socket)
    try:
        with pytest.raises(FetchError, match="handshake stopped by test"):
            fetch_bytes(
                "https://media.example/file",
                policy=policy(allowed_origins=None, block_private_addresses=True),
            )
    finally:
        server.close()

    assert resolver.call_count == 1
    assert connected == [(public, 443)]
    assert wrapped == [(True, ssl.CERT_REQUIRED, "media.example")]


def test_pinned_connection_falls_back_through_approved_addresses(mocker):
    from cast.safe_fetch import _PinnedAddresses

    sentinel = object()
    create = mocker.patch("cast.safe_fetch.create_connection", side_effect=[OSError("down"), sentinel])

    pinned = _PinnedAddresses("media.example", ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])

    assert pinned.create_connection(("media.example", 443), 3.0) is sentinel
    assert [call.args[0] for call in create.call_args_list] == [
        ("93.184.216.34", 443),
        ("2606:2800:220:1:248:1893:25c8:1946", 443),
    ]


def test_pinned_connection_raises_last_error_when_all_addresses_fail(mocker):
    from cast.safe_fetch import _PinnedAddresses

    mocker.patch("cast.safe_fetch.create_connection", side_effect=[OSError("first"), OSError("last")])

    with pytest.raises(OSError, match="last"):
        _PinnedAddresses("media.example", ["93.184.216.34", "1.1.1.1"]).create_connection(("media.example", 443))


@pytest.mark.parametrize(("host", "addresses"), [("other.example", ["93.184.216.34"]), ("media.example", [])])
def test_pinned_connection_refuses_other_hosts_and_empty_pins(mocker, host, addresses):
    from cast.safe_fetch import _PinnedAddresses

    create = mocker.patch("cast.safe_fetch.create_connection")

    with pytest.raises(OSError, match="not the approved fetch host"):
        _PinnedAddresses("media.example", addresses).create_connection((host, 443))

    create.assert_not_called()


def test_open_url_refuses_redirects_with_pinned_addresses(mocker):
    build_opener = mocker.patch("cast.safe_fetch.build_opener")

    with pytest.raises(ValueError, match="cannot follow redirects"):
        open_url(Request("https://media.example/file"), timeout=1.0, pinned_addresses=["93.184.216.34"])

    build_opener.assert_not_called()


def test_open_url_with_pinned_addresses_bypasses_proxies(mocker):
    from urllib.request import ProxyHandler

    from cast.safe_fetch import _PinnedHTTPHandler, _PinnedHTTPSHandler

    opener = mocker.Mock()
    opener.open.return_value = FakeResponse(b"ok")
    build_opener = mocker.patch("cast.safe_fetch.build_opener", return_value=opener)
    request = Request("https://media.example/file")

    open_url(request, timeout=1.0, follow_redirects=False, pinned_addresses=["93.184.216.34"])

    handlers = build_opener.call_args.args
    proxy, http_handler, https_handler, *rest = handlers
    assert isinstance(proxy, ProxyHandler) and proxy.proxies == {}
    assert isinstance(http_handler, _PinnedHTTPHandler) and isinstance(https_handler, _PinnedHTTPSHandler)
    assert http_handler.pinned is https_handler.pinned
    assert http_handler.pinned.hostname == "media.example"
    assert http_handler.pinned.addresses == ("93.184.216.34",)
    assert rest == [NoRedirectHandler]
    opener.open.assert_called_once_with(request, timeout=1.0)
