import sys
import types

import pytest
from django.urls import reverse
from django.utils.translation import override

from cast import storage_errors
from cast.devdata import create_transcript
from cast.views import transcript_public


class FakeEndpointConnectionError(Exception):
    """Stand-in for botocore's EndpointConnectionError, which is not an OSError."""


ENDPOINTS = [
    pytest.param("cast:webvtt-transcript", "vtt", {"vtt": "WEBVTT\n"}, id="webvtt"),
    pytest.param("cast:podlove-transcript-json", "podlove", {"podlove": {"transcripts": []}}, id="podlove"),
    pytest.param("cast:podcastindex-transcript-json", "dote", {"dote": {"lines": []}}, id="podcastindex"),
]


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,field_name,artifact", ENDPOINTS)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ConnectionError("connection refused"), id="connection-error"),
        pytest.param(TimeoutError("timed out"), id="timeout"),
        pytest.param(FakeEndpointConnectionError("Failed to resolve 's3.example'"), id="storage-backend"),
    ],
)
def test_transcript_storage_outage_returns_503(client, episode, mocker, url_name, field_name, artifact, error):
    # Given a transcript whose storage backend cannot be reached right now
    transcript = create_transcript(audio=episode.podcast_audio, **artifact)
    mocker.patch.object(
        storage_errors,
        "TRANSIENT_STORAGE_ERRORS",
        (*storage_errors.TRANSIENT_STORAGE_ERRORS, FakeEndpointConnectionError),
    )
    storage = getattr(transcript, field_name).storage
    mocker.patch.object(storage, "open", side_effect=error)

    # When the transcript is requested
    r = client.get(reverse(url_name, kwargs={"pk": transcript.id}))

    # Then the client gets a retryable 503 instead of a server error or a false 404
    assert r.status_code == 503
    assert r["Retry-After"] == str(transcript_public.STORAGE_UNAVAILABLE_RETRY_AFTER)
    assert r.content.decode("utf-8") == "Transcript storage temporarily unavailable"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name,artifact,later_read",
    [
        pytest.param("cast:webvtt-transcript", {"vtt": "WEBVTT\n"}, "public_webvtt_content", id="webvtt"),
        pytest.param(
            "cast:podlove-transcript-json", {"podlove": {"transcripts": []}}, "public_podlove_data", id="podlove"
        ),
        pytest.param(
            "cast:podcastindex-transcript-json", {"dote": {"lines": [{}]}}, "public_dote_data", id="podcastindex"
        ),
    ],
)
def test_outage_after_the_artifact_read_returns_503(client, episode, mocker, url_name, artifact, later_read):
    # Given the artifact read succeeds but a later sidecar read hits the outage
    transcript = create_transcript(audio=episode.podcast_audio, **artifact)
    mocker.patch.object(transcript_public.public, later_read, side_effect=TimeoutError("timed out"))

    # When the transcript is requested
    r = client.get(reverse(url_name, kwargs={"pk": transcript.id}))

    # Then the whole view answers 503
    assert r.status_code == 503
    assert r["Retry-After"] == str(transcript_public.STORAGE_UNAVAILABLE_RETRY_AFTER)


@pytest.mark.django_db
def test_non_transient_storage_error_still_raises(client, episode, mocker):
    # Given a configuration error such as missing credentials
    transcript = create_transcript(audio=episode.podcast_audio, vtt="WEBVTT\n")

    class NoCredentialsError(Exception):
        pass

    mocker.patch.object(transcript.vtt.storage, "open", side_effect=NoCredentialsError())

    # Then it is not hidden behind a retryable 503
    with pytest.raises(NoCredentialsError):
        client.get(reverse("cast:webvtt-transcript", kwargs={"pk": transcript.id}))


def _client_error(status: int, code: str) -> Exception:
    class ClientError(Exception):
        def __init__(self, response):
            super().__init__(code)
            self.response = response

    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}})


def _retries_exceeded(last: Exception) -> Exception:
    class RetriesExceededError(Exception):
        def __init__(self, last_exception):
            super().__init__("Max Retries Exceeded")
            self.last_exception = last_exception

    return RetriesExceededError(last)


def _chained(cause: Exception) -> Exception:
    error = RuntimeError("wrapped")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error,expected",
    [
        pytest.param(_client_error(503, "SlowDown"), True, id="s3-slowdown"),
        pytest.param(_client_error(500, "InternalError"), True, id="s3-internal"),
        pytest.param(_client_error(404, "NoSuchKey"), False, id="s3-missing"),
        pytest.param(_client_error(403, "AccessDenied"), False, id="s3-denied"),
        pytest.param(ConnectionResetError(), True, id="connection-reset"),
        pytest.param(FileNotFoundError(), False, id="file-missing"),
        pytest.param(ValueError(), False, id="other"),
        pytest.param(_retries_exceeded(TimeoutError()), True, id="s3transfer-retries-exceeded"),
        pytest.param(_retries_exceeded(ValueError()), False, id="retries-exceeded-other"),
        pytest.param(_chained(ConnectionError()), True, id="chained-connection-error"),
        pytest.param(
            _chained(_chained(_chained(_chained(_chained(ConnectionError()))))), False, id="chained-beyond-depth-limit"
        ),
    ],
)
def test_is_transient_storage_error(error, expected):
    assert storage_errors.is_transient_storage_error(error) is expected


def test_transient_storage_errors_include_botocore_transport_errors_when_installed(monkeypatch):
    botocore = types.ModuleType("botocore")
    exceptions = types.ModuleType("botocore.exceptions")

    class BotoConnectionError(Exception):
        pass

    class HTTPClientError(Exception):
        pass

    class SSLError(BotoConnectionError):
        pass

    exceptions.ConnectionError = BotoConnectionError  # type: ignore[attr-defined]

    class IncompleteReadError(Exception):
        pass

    exceptions.SSLError = SSLError  # type: ignore[attr-defined]
    exceptions.IncompleteReadError = IncompleteReadError  # type: ignore[attr-defined]
    exceptions.HTTPClientError = HTTPClientError  # type: ignore[attr-defined]
    botocore.exceptions = exceptions  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exceptions)

    transient, permanent = storage_errors._storage_error_types()

    assert BotoConnectionError in transient
    assert HTTPClientError in transient
    assert IncompleteReadError in transient
    assert permanent == (SSLError,)


def test_transient_storage_errors_without_botocore(monkeypatch):
    monkeypatch.setitem(sys.modules, "botocore.exceptions", None)

    assert storage_errors._storage_error_types() == ((ConnectionError, TimeoutError), ())


def test_permanent_storage_errors_are_not_transient(monkeypatch):
    class SSLError(ConnectionError):
        pass

    monkeypatch.setattr(storage_errors, "PERMANENT_STORAGE_ERRORS", (SSLError,))

    assert storage_errors.is_transient_storage_error(SSLError()) is False
    # A wrapped TLS failure is still a storage failure, not a missing file.
    wrapped = OSError("read failed")
    wrapped.__cause__ = SSLError()
    assert storage_errors.is_storage_failure(wrapped) is True
    assert storage_errors.is_transient_storage_error(wrapped) is False


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,field_name,artifact", ENDPOINTS)
def test_permanent_storage_error_is_not_reported_as_missing_file(
    client, episode, mocker, url_name, field_name, artifact
):
    # Given a TLS failure, which botocore raises as a ConnectionError (an OSError)
    class SSLError(ConnectionError):
        pass

    transcript = create_transcript(audio=episode.podcast_audio, **artifact)
    mocker.patch.object(storage_errors, "PERMANENT_STORAGE_ERRORS", (SSLError,))
    mocker.patch.object(
        getattr(transcript, field_name).storage, "open", side_effect=SSLError("certificate verify failed")
    )

    # Then it stays a server error instead of a 404 or a retryable 503
    with pytest.raises(SSLError):
        client.get(reverse(url_name, kwargs={"pk": transcript.id}))


def _html_urls(transcript, episode) -> list[str]:
    return [
        episode.get_transcript_url(),
        reverse("cast:html-transcript-no-post", kwargs={"transcript_pk": transcript.pk}),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("language,message", [("en", "not available right now"), ("de", "gerade nicht verfügbar")])
@pytest.mark.parametrize(
    "error", [ConnectionError("connection refused"), FakeEndpointConnectionError("Failed to resolve 's3.example'")]
)
def test_transcript_pages_say_that_the_storage_is_unavailable(client, episode, mocker, error, language, message):
    # Given a transcript whose storage does not answer
    transcript = create_transcript(audio=episode.podcast_audio, podlove={"transcripts": [{"text": "Hello"}]})
    mocker.patch.object(
        storage_errors,
        "TRANSIENT_STORAGE_ERRORS",
        (*storage_errors.TRANSIENT_STORAGE_ERRORS, FakeEndpointConnectionError),
    )
    urls = _html_urls(transcript, episode)
    mocker.patch.object(transcript.podlove.storage, "open", side_effect=error)
    with override(language):
        responses = [client.get(url) for url in urls]
    mocker.stopall()

    # Then the pages say so instead of a server error or an empty transcript, which a page cache would keep
    for response in responses:
        assert response.status_code == 503
        assert response["Retry-After"] == str(transcript_public.STORAGE_UNAVAILABLE_RETRY_AFTER)
        assert message in response.content.decode()

    # And the transcript is there as soon as the storage answers
    for url in urls:
        assert "Hello" in client.get(url).content.decode()


@pytest.mark.django_db
def test_transcript_page_with_a_missing_file_stays_available(client, episode):
    transcript = create_transcript(audio=episode.podcast_audio, podlove={"transcripts": [{"text": "Hello"}]})
    transcript.podlove.storage.delete(transcript.podlove.name)

    for url in _html_urls(transcript, episode):
        assert client.get(url).status_code == 200
