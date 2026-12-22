"""Tell storage outages and configuration errors apart from missing files."""

from __future__ import annotations

# S3 answers with these when the service itself is briefly unavailable.
RETRYABLE_STORAGE_STATUS_CODES = frozenset({500, 502, 503, 504})
RETRYABLE_STORAGE_ERROR_CODES = frozenset({"InternalError", "RequestTimeout", "ServiceUnavailable", "SlowDown"})


def _storage_error_types() -> tuple[tuple[type[BaseException], ...], tuple[type[BaseException], ...]]:
    """Return ``(transient, permanent)`` exception types of the media storage.

    ``ConnectionError`` and ``TimeoutError`` are ``OSError`` subclasses, so they
    must be told apart from the ``OSError`` "file missing" case. botocore (S3
    via django-storages) raises its own transport errors, such as
    ``EndpointConnectionError`` for a failed DNS lookup, which are not
    ``OSError`` at all. Configuration errors such as ``NoCredentialsError`` and
    TLS failures (botocore's ``SSLError`` is a ``ConnectionError``) stay server
    errors: retrying cannot fix them.
    """
    transient: tuple[type[BaseException], ...] = (ConnectionError, TimeoutError)
    try:
        from botocore.exceptions import (
            ConnectionError as BotoConnectionError,
            HTTPClientError,
            IncompleteReadError,
            SSLError,
        )
    except ImportError:
        return transient, ()
    return (*transient, BotoConnectionError, HTTPClientError, IncompleteReadError), (SSLError,)


TRANSIENT_STORAGE_ERRORS, PERMANENT_STORAGE_ERRORS = _storage_error_types()


def _is_retryable_client_error(exc: BaseException) -> bool:
    # botocore's ClientError carries the S3 response; duck-typed so botocore stays optional.
    response = getattr(exc, "response", None)
    if not isinstance(response, dict) or type(exc).__name__ != "ClientError":
        return False
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = response.get("Error", {}).get("Code")
    return status in RETRYABLE_STORAGE_STATUS_CODES or code in RETRYABLE_STORAGE_ERROR_CODES


def _storage_failure_kind(exc: BaseException | None) -> str | None:
    """Classify ``exc`` or the error it wraps as a ``"transient"`` or ``"permanent"`` storage failure.

    Wrappers such as s3transfer's ``RetriesExceededError`` keep the last
    transport error in ``last_exception``; chained errors in ``__cause__``.
    """
    for _depth in range(5):
        if exc is None:
            return None
        if isinstance(exc, PERMANENT_STORAGE_ERRORS):
            return "permanent"
        if isinstance(exc, TRANSIENT_STORAGE_ERRORS) or _is_retryable_client_error(exc):
            return "transient"
        exc = getattr(exc, "last_exception", None) or exc.__cause__
    return None


def is_transient_storage_error(exc: BaseException) -> bool:
    return _storage_failure_kind(exc) == "transient"


def is_storage_failure(exc: BaseException) -> bool:
    """Whether an ``OSError`` from a read is a storage failure rather than a missing file."""
    return _storage_failure_kind(exc) is not None
