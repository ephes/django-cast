from urllib.request import Request

from cast.safe_fetch import NoRedirectHandler, open_url


class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def read(self, size: int = -1) -> bytes:
        return self.content if size < 0 else self.content[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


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
