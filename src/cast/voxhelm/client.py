from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from contextlib import suppress
from http.client import HTTPException
from itertools import chain
from threading import BoundedSemaphore, Thread
from time import monotonic, sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from django.http import HttpRequest
from wagtail.models import Site

from cast.safe_fetch import (
    ReadableResponse,
    ResponseTooLarge,
    open_upload,
    open_url,
    read_http_error_detail,
    read_response_bytes,
)

from .exceptions import VoxhelmConnectionError, VoxhelmError
from .settings import (
    API_BASE_SETTING,
    DEFAULT_UPLOAD_MAX_BYTES,
    PRIORITIES,
    UPLOAD_AUDIO_SETTING,
    get_bool_setting,
    get_float_setting,
    get_priority_setting,
    get_setting,
    get_upload_max_bytes_setting,
    require_setting,
    validate_api_base,
    validate_duration,
)

TERMINAL_JOB_STATES = {"succeeded", "failed", "canceled", "expired"}
KNOWN_SPEAKER_STRATEGY = "pyannote_known_speaker"
MAX_VOXHELM_ARTIFACT_BYTES = 10 * 1024 * 1024
MAX_VOXHELM_API_RESPONSE_BYTES = 1024 * 1024
MAX_VOXHELM_ERROR_BYTES = 16 * 1024
# Voxhelm answers an upload only after it has copied the whole file twice.
MIN_UPLOAD_TIMEOUT_SECONDS = 300.0

logger = logging.getLogger(__name__)

# Timed-out DNS/HTTP work retains its slot until the underlying call actually exits.
_POLL_SLOTS = BoundedSemaphore(4)


def normalize_api_base(api_base: str) -> tuple[str, str]:
    normalized = api_base.rstrip("/")
    if normalized.endswith("/v1"):
        return normalized[: -len("/v1")], normalized
    return normalized, f"{normalized}/v1"


class VoxhelmClient:
    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str = "auto",
        language: str = "",
        diarization_enabled: bool = False,
        known_speaker_enabled: bool = False,
        poll_interval_seconds: float = 2.0,
        job_timeout_seconds: float = 900.0,
        request_timeout_seconds: float = 30.0,
        priority: str = "normal",
        upload_audio: bool = False,
        upload_max_bytes: int = DEFAULT_UPLOAD_MAX_BYTES,
    ) -> None:
        if not isinstance(diarization_enabled, bool):
            raise TypeError("diarization_enabled must be a bool.")
        if not isinstance(known_speaker_enabled, bool):
            raise TypeError("known_speaker_enabled must be a bool.")
        if priority not in PRIORITIES:
            raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}.")
        self.root_url, self.api_base = normalize_api_base(api_base)
        self.api_key = api_key
        self.model = model
        self.language = language
        self.diarization_enabled = diarization_enabled
        self.known_speaker_enabled = known_speaker_enabled
        self.poll_interval_seconds = validate_duration("poll_interval_seconds", poll_interval_seconds)
        self.job_timeout_seconds = validate_duration("job_timeout_seconds", job_timeout_seconds)
        self.request_timeout_seconds = validate_duration("request_timeout_seconds", request_timeout_seconds)
        self.priority = priority
        self.upload_audio = upload_audio
        self.upload_max_bytes = upload_max_bytes

    @classmethod
    def from_settings(cls, *, request_or_site: HttpRequest | Site | None = None) -> VoxhelmClient:
        return cls(
            api_base=validate_api_base(require_setting(API_BASE_SETTING, request_or_site=request_or_site)),
            api_key=require_setting("CAST_VOXHELM_API_KEY", request_or_site=request_or_site),
            model=str(get_setting("CAST_VOXHELM_MODEL", "auto", request_or_site=request_or_site)).strip() or "auto",
            language=str(get_setting("CAST_VOXHELM_LANGUAGE", "", request_or_site=request_or_site)).strip(),
            diarization_enabled=get_bool_setting(
                "CAST_VOXHELM_DIARIZATION_ENABLED", False, request_or_site=request_or_site
            ),
            known_speaker_enabled=get_bool_setting(
                "CAST_VOXHELM_KNOWN_SPEAKER_ENABLED", False, request_or_site=request_or_site
            ),
            poll_interval_seconds=get_float_setting(
                "CAST_VOXHELM_POLL_INTERVAL", 2.0, request_or_site=request_or_site
            ),
            job_timeout_seconds=get_float_setting("CAST_VOXHELM_POLL_TIMEOUT", 900.0, request_or_site=request_or_site),
            request_timeout_seconds=get_float_setting(
                "CAST_VOXHELM_REQUEST_TIMEOUT", 30.0, request_or_site=request_or_site
            ),
            priority=get_priority_setting(),
            upload_audio=get_bool_setting(UPLOAD_AUDIO_SETTING, False),
            upload_max_bytes=get_upload_max_bytes_setting(),
        )

    def build_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if path.startswith("/"):
            return f"{self.root_url}{path}"
        return f"{self.api_base}/{path.lstrip('/')}"

    def should_send_auth(self, url: str) -> bool:
        root_parts = urlsplit(self.root_url)
        target_parts = urlsplit(url)
        return (target_parts.scheme, target_parts.netloc) == (root_parts.scheme, root_parts.netloc)

    def build_artifact_url(self, artifact_path: str) -> str:
        url = self.build_url(artifact_path)
        if not self.should_send_auth(url):
            raise VoxhelmError("Voxhelm artifact URL must be relative or use the configured Voxhelm origin.")
        return url

    def request_bytes(
        self,
        *,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        max_bytes: int | None = None,
        follow_redirects: bool = True,
    ) -> bytes:
        url = self.build_url(path)
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {}
        if self.should_send_auth(url):
            headers["Authorization"] = f"Bearer {self.api_key}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=body, headers=headers, method=method)
        return self._read_answer(
            lambda: open_url(request, timeout=self.request_timeout_seconds, follow_redirects=follow_redirects),
            max_bytes=max_bytes,
        )

    @staticmethod
    def _read_answer(send: Callable[[], ReadableResponse], *, max_bytes: int | None) -> bytes:
        try:
            with send() as response:
                return read_response_bytes(response, max_bytes=max_bytes)
        except ResponseTooLarge as exc:
            raise VoxhelmError(f"Voxhelm response exceeded the maximum size of {exc.max_bytes} bytes.") from exc
        except HTTPError as exc:
            try:
                detail = read_http_error_detail(exc, max_bytes=MAX_VOXHELM_ERROR_BYTES)
            except (HTTPException, OSError, ValueError):
                # The status is known; a lost error body must not hide it.
                detail = str(exc.reason)
            finally:
                # Closing the owned stream must not mask the HTTP status.
                with suppress(Exception):
                    exc.close()
            error = VoxhelmError(f"Voxhelm request failed with status {exc.code}: {detail}")
            error.status_code, error.detail = exc.code, detail
            raise error from exc
        except URLError as exc:
            raise VoxhelmConnectionError(f"Voxhelm request failed: {exc.reason}") from exc
        except (HTTPException, OSError) as exc:
            # Raised outside URLError: a connection closed before or while the
            # response arrives (RemoteDisconnected, IncompleteRead, resets, timeouts).
            raise VoxhelmConnectionError(f"Voxhelm request failed: {exc!r}") from exc

    def request_json(self, *, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = self.request_bytes(
            method=method,
            path=path,
            payload=payload,
            max_bytes=MAX_VOXHELM_API_RESPONSE_BYTES,
            follow_redirects=False,
        )
        return self._parse_answer(raw)

    @staticmethod
    def _parse_answer(raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            # Treat unreadable bodies as lost replies so polling can retry.
            raise VoxhelmConnectionError(f"Voxhelm returned an incomplete or invalid JSON response: {exc}") from exc
        if not isinstance(data, dict):
            raise VoxhelmError("Voxhelm returned a non-object JSON payload.")
        return data

    def stage_upload(self, chunks: Iterable[bytes], *, size: int, filename: str, content_type: str) -> str:
        """Send a file to Voxhelm piece by piece and return the id of the staged upload."""
        boundary = uuid4().hex
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("ascii")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        request = Request(
            self.build_url("uploads"),
            data=chain([head], chunks, [tail]),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                # Voxhelm refuses uploads without it.
                "Content-Length": str(len(head) + size + len(tail)),
            },
            method="POST",
        )
        timeout = max(self.request_timeout_seconds, MIN_UPLOAD_TIMEOUT_SECONDS)
        answer = self._parse_answer(
            self._read_answer(lambda: open_upload(request, timeout=timeout), max_bytes=MAX_VOXHELM_API_RESPONSE_BYTES)
        )
        upload_id = answer.get("id")
        if not isinstance(upload_id, str) or not upload_id or answer.get("size_bytes") != size:
            raise VoxhelmError("Voxhelm did not confirm the complete upload of the audio file.")
        return upload_id

    def submit_transcription_job(
        self,
        *,
        source_url: str = "",
        upload_id: str = "",
        task_ref: str,
        context: dict[str, Any],
        speaker_count: int | None = None,
        diarization_enabled: bool | None = None,
        known_speakers: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if speaker_count is not None and (
            not isinstance(speaker_count, int) or isinstance(speaker_count, bool) or speaker_count < 1
        ):
            raise VoxhelmError("speaker_count must be a positive integer when provided.")
        send_diarization = self.diarization_enabled if diarization_enabled is None else diarization_enabled
        if not isinstance(send_diarization, bool):
            raise TypeError("diarization_enabled must be a bool when provided.")
        payload = {
            "job_type": "transcribe",
            "priority": self.priority,
            "lane": "batch",
            "backend": "auto",
            "model": self.model,
            "input": {"kind": "upload", "upload_id": upload_id} if upload_id else {"kind": "url", "url": source_url},
            "output": {"formats": ["podlove", "dote", "vtt"]},
            "context": context,
            "task_ref": task_ref,
        }
        if self.language:
            payload["language"] = self.language
        if send_diarization:
            diarization: dict[str, Any] = {"enabled": True}
            # A fixed speaker count makes pyannote merge two similar voices and
            # spend the freed label on noise. Known-speaker jobs name speakers by
            # their voice references instead, so the count is only a hint for
            # plain diarization.
            if speaker_count is not None and not known_speakers:
                diarization["num_speakers"] = speaker_count
            if known_speakers:
                diarization["strategy"] = KNOWN_SPEAKER_STRATEGY
                diarization["known_speakers"] = known_speakers
            payload["diarization"] = diarization
        return self.request_json(method="POST", path="jobs", payload=payload)

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self.request_json(method="GET", path=f"jobs/{job_id}")

    def _poll_with_timeout(self, job_id: str, timeout: float) -> dict[str, Any]:
        if not _POLL_SLOTS.acquire(blocking=False):
            raise VoxhelmConnectionError("Voxhelm polling capacity is exhausted; retry later.")
        result: Future[dict[str, Any]] = Future()

        def poll() -> None:
            try:
                result.set_result(self.get_job(job_id))
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                _POLL_SLOTS.release()

        try:
            Thread(target=poll, daemon=True).start()
        except BaseException:
            _POLL_SLOTS.release()
            raise
        try:
            return result.result(timeout=timeout)
        except FutureTimeoutError as exc:
            raise VoxhelmConnectionError("Voxhelm polling exchange exceeded its elapsed deadline.") from exc

    def look_at_job(self, job_id: str) -> dict[str, Any]:
        """Return the current job payload, or nothing while the service cannot be reached."""
        try:
            return self._poll_with_timeout(job_id, self.request_timeout_seconds)
        except VoxhelmConnectionError as exc:
            logger.warning("Polling Voxhelm job %s failed, retrying: %s", job_id, exc)
            return {}

    def wait_for_job(self, job_id: str) -> dict[str, Any]:
        deadline = monotonic() + self.job_timeout_seconds
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise VoxhelmError(f"Timed out waiting for Voxhelm job {job_id}.")
            try:
                job_payload = self._poll_with_timeout(job_id, min(remaining, self.request_timeout_seconds))
            except VoxhelmConnectionError as exc:
                if monotonic() >= deadline:
                    raise VoxhelmError(f"Timed out waiting for Voxhelm job {job_id}: {exc}") from exc
                logger.warning("Polling Voxhelm job %s failed, retrying: %s", job_id, exc)
            else:
                if monotonic() >= deadline:
                    raise VoxhelmError(f"Timed out waiting for Voxhelm job {job_id}.")
                if str(job_payload.get("state", "")) in TERMINAL_JOB_STATES:
                    return job_payload
            remaining = deadline - monotonic()
            if remaining > 0:
                sleep(min(self.poll_interval_seconds, remaining))

    def download_artifact(self, artifact_path: str) -> bytes:
        return self.request_bytes(
            method="GET",
            path=self.build_artifact_url(artifact_path),
            max_bytes=MAX_VOXHELM_ARTIFACT_BYTES,
            follow_redirects=False,
        )
