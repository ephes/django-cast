"""The client for the conversion service: what counts as an answer, and what an error may tell."""

import json
from io import BytesIO
from uuid import uuid4

import pytest

from cast.mediahelm import MediahelmClient, MediahelmError, SourceError
from tests.mediahelm_service import KEY, running_service


@pytest.fixture
def server(settings):
    with running_service() as service:
        settings.CAST_MEDIAHELM_API_BASE = f"{service.url}/"
        settings.CAST_MEDIAHELM_API_KEY = KEY
        yield service


def answer_with(server, content, status=200):
    server.handle = lambda *request: (status, content)


@pytest.mark.parametrize(
    "content", [b"<h1>Welcome</h1>", b"[]", b"{}", b'{"id": 1, "state": "queued"}', b"[" * 200_000]
)
def test_a_page_of_another_server_is_no_answer(server, content):
    answer_with(server, content)
    with pytest.raises(MediahelmError) as raised:
        MediahelmClient().look("a")
    assert (raised.value.code, raised.value.retry) == ("unreachable", True)


@pytest.mark.parametrize(
    "status, content, code, retry",
    [
        (502, b"<h1>Bad Gateway</h1>", "unreachable", True),
        (404, b"", "unreachable", True),
        (404, {"error": "nothing here"}, "unreachable", True),
        (404, {"error": {"code": "not_found", "retry": False}}, "not_found", False),
        (429, {"error": {"code": "quota_exceeded", "retry": True}}, "quota_exceeded", True),
    ],
)
def test_only_the_service_itself_can_say_that_a_job_is_gone(server, status, content, code, retry):
    answer_with(server, content, status)
    with pytest.raises(MediahelmError) as raised:
        MediahelmClient().look("a")
    assert (raised.value.code, raised.value.retry) == (code, retry)
    assert str(status) in str(raised.value)


@pytest.mark.parametrize("address", ["http://127.0.0.1:9", "http://"])
def test_an_error_tells_neither_key_nor_address(settings, address):
    settings.CAST_MEDIAHELM_API_BASE, settings.CAST_MEDIAHELM_API_KEY = address, KEY
    with pytest.raises(MediahelmError) as raised:
        MediahelmClient().look("a")
    assert raised.value.code == "unreachable"
    assert KEY not in repr(raised.value) and raised.value.__suppress_context__


def test_a_key_with_a_line_break_does_not_show_up(settings):
    settings.CAST_MEDIAHELM_API_BASE, settings.CAST_MEDIAHELM_API_KEY = "http://127.0.0.1:9", f"{KEY}\n"
    with pytest.raises(MediahelmError) as raised:
        MediahelmClient().look("a")
    assert KEY not in str(raised.value)


def test_a_connection_that_breaks_while_reading(mocker):
    answer = mocker.Mock()
    answer.read.side_effect = ConnectionResetError
    with pytest.raises(MediahelmError, match="ConnectionResetError"):
        MediahelmClient._read(answer, 1)


@pytest.mark.parametrize("read", [lambda size: b"", lambda size: 1 / 0], ids=["short", "broken"])
def test_a_storage_that_fails_is_not_taken_for_the_service(server, mocker, read):
    client = MediahelmClient()
    job = client.create(uuid4(), "video", 10, {})
    source = mocker.Mock(read=read)
    with pytest.raises(SourceError):
        client.send(job["id"], source, offset=0, length=10)


def test_a_result_that_is_longer_than_announced_ends_early(server):
    client = MediahelmClient()
    answer_with(server, b"x" * 1_000_000)
    target = BytesIO()
    with pytest.raises(MediahelmError, match="bad_download"):
        client.fetch("a", 0, {"size": 10, "sha256": ""}, target)
    assert len(target.getvalue()) < 1_000_000


def test_requests_are_what_the_service_documents(server):
    client, key = MediahelmClient(), uuid4()
    job = client.create(key, "video", 4, {"long_edge": 1920, "max_fps": 30})
    assert client.send(job["id"], BytesIO(b"film"), offset=0, length=4)["state"] == "queued"
    client.delete(job["id"])
    client.delete(job["id"])
    assert server.requests == [
        ("POST", "/v1/jobs"),
        ("PUT", f"/v1/jobs/{job['id']}/input?offset=0"),
        ("DELETE", f"/v1/jobs/{job['id']}"),
        ("DELETE", f"/v1/jobs/{job['id']}"),
    ]
    assert json.dumps(server.bodies) == json.dumps([{"long_edge": 1920, "max_fps": 30}])
