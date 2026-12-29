"""The HTTP client for Mediahelm, a separate service that converts images and videos.

This module knows no models. ``cast.conversion`` decides what is sent and when.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from hashlib import sha256
from http.client import HTTPException
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request
from uuid import UUID

from . import appsettings
from .safe_fetch import open_upload

# A worker of the site waits for so long at most until the service answers.
ANSWER_SECONDS = 10.0
# The same while a file is on its way: for each part of it, not for all of it.
TRANSFER_SECONDS = 60.0
CHUNK_BYTES = 256 * 1024
MAX_ANSWER_BYTES = 1024 * 1024


def is_configured() -> bool:
    """Whether this site has its images and videos converted by the service."""
    return bool(appsettings.CAST_MEDIAHELM_API_BASE and appsettings.CAST_MEDIAHELM_API_KEY)


class MediahelmError(Exception):
    """The service refused something, or there was no usable answer (``UNREACHABLE``).

    ``retry`` tells whether the same request can work later. The text never contains the key.
    """

    UNREACHABLE = "unreachable"

    def __init__(self, code: str, detail: str = "", *, retry: bool = True) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.retry = retry


class SourceError(Exception):
    """The file of the site could not be read to its end."""


class MediahelmClient:
    """One method for each request. An answer about a job is the job as the service describes it."""

    def __init__(self) -> None:
        self._base = appsettings.CAST_MEDIAHELM_API_BASE.rstrip("/")
        self._authorization = f"Bearer {appsettings.CAST_MEDIAHELM_API_KEY}"

    def create(self, key: UUID, kind: str, size: int, request: dict[str, Any]) -> dict[str, Any]:
        """Create the job, or return the one that has this key already."""
        body = json.dumps({"key": str(key), "kind": kind, "size": size, **request}).encode()
        return self._job("POST", "/v1/jobs", body)

    def look(self, job_id: str) -> dict[str, Any]:
        return self._job("GET", self._path(job_id))

    def send(self, job_id: str, source: IO[bytes], *, offset: int, length: int) -> dict[str, Any]:
        """Send the next ``length`` bytes of the source, which begin at ``offset``."""
        return self._job("PUT", f"{self._path(job_id)}/input?offset={offset}", _parts(source, length), length)

    def fetch(self, job_id: str, number: int, output: dict[str, Any], target: IO[bytes]) -> None:
        """Write one result to the target and check it."""
        digest, size = sha256(), 0
        with self._open("GET", f"{self._path(job_id)}/outputs/{number}", timeout=TRANSFER_SECONDS) as answer:
            while size <= output["size"] and (chunk := self._read(answer, CHUNK_BYTES)):
                size += len(chunk)
                digest.update(chunk)
                target.write(chunk)
        if (size, digest.hexdigest()) != (output["size"], output["sha256"]):
            raise MediahelmError("bad_download", "a result arrived incomplete or changed")
        target.seek(0)

    def delete(self, job_id: str) -> None:
        with self._open("DELETE", self._path(job_id)):
            pass

    @staticmethod
    def _path(job_id: str) -> str:
        return f"/v1/jobs/{quote(job_id, safe='')}"

    def _job(self, method: str, path: str, body: Any = None, length: int | None = None) -> dict[str, Any]:
        timeout = ANSWER_SECONDS if length is None else TRANSFER_SECONDS
        with self._open(method, path, body, length, timeout=timeout) as answer:
            job = _parse(self._read(answer, MAX_ANSWER_BYTES))
        if not isinstance(job.get("id"), str) or not isinstance(job.get("state"), str):
            raise MediahelmError(MediahelmError.UNREACHABLE, "the answer describes no job")
        return job

    def _open(
        self, method: str, path: str, body: Any = None, length: int | None = None, *, timeout: float = ANSWER_SECONDS
    ) -> Any:
        headers = {"Authorization": self._authorization}
        if body is not None:
            headers["Content-Type"] = "application/json" if length is None else "application/octet-stream"
        if length is not None:
            headers["Content-Length"] = str(length)
        try:
            return open_upload(Request(self._base + path, data=body, headers=headers, method=method), timeout=timeout)
        except HTTPError as error:
            raise self._refusal(error) from None
        except (OSError, HTTPException, ValueError) as error:
            raise _no_answer(error) from None

    def _refusal(self, answer: HTTPError) -> MediahelmError:
        with answer:
            try:
                error = _parse(self._read(answer, MAX_ANSWER_BYTES)).get("error")
            except MediahelmError:
                error = None
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            # A proxy in front of the service has answered.
            return MediahelmError(MediahelmError.UNREACHABLE, f"HTTP {answer.code}")
        return MediahelmError(error["code"], f"HTTP {answer.code}", retry=error.get("retry") is not False)

    @staticmethod
    def _read(answer: Any, size: int) -> bytes:
        try:
            return answer.read(size)
        except (OSError, HTTPException, ValueError) as error:
            raise _no_answer(error) from None


def _no_answer(error: Exception) -> MediahelmError:
    # Only the kind of error: its text could quote what was sent.
    reason = getattr(error, "reason", None)
    return MediahelmError(
        MediahelmError.UNREACHABLE, type(reason if isinstance(reason, Exception) else error).__name__
    )


def _parse(answer: bytes) -> dict[str, Any]:
    try:
        data = json.loads(answer)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise MediahelmError(MediahelmError.UNREACHABLE, "the answer is not a JSON object")
    return data


def _parts(source: IO[bytes], length: int) -> Iterator[bytes]:
    while length:
        try:
            chunk = source.read(min(CHUNK_BYTES, length))
        except Exception as error:  # Every storage has errors of its own.
            raise SourceError("The storage stopped sending the original.") from error
        if not chunk:
            raise SourceError("The original is shorter than before.")
        length -= len(chunk)
        yield chunk
