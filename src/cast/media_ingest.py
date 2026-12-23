"""Shared policy and transport primitives for media ingestion."""

from __future__ import annotations

import hashlib
import logging
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.core.cache import cache, caches
from django.core.files import locks
from django.db import transaction

from . import appsettings
from .cache_policy import ATOMIC_ADD_BACKENDS, warn_best_effort
from .file_replacement import FileFieldReplacementGuard, fresh_file_name
from .media_derivation import normalize_model_save_arguments
from .media_probe import media_probe_budget
from .models.audio import AudioDurationProbeError, AudioDurationProbeTimeout

logger = logging.getLogger(__name__)

AUDIO_FILE_FIELDS = ("m4a", "mp3", "oga", "opus")


@dataclass(frozen=True)
class IngestPolicy:
    """Bound cumulative probe work and identify stored file fields."""

    probe_seconds: float | None
    file_fields: tuple[str, ...]


class MediaIngestError(Exception):
    """Base class for failures at the media-ingestion boundary."""


class MediaUploadInProgress(MediaIngestError):
    """The user already has a media upload in progress."""


class MediaProbeTimeout(MediaIngestError):
    """Media probing exceeded the cumulative ingest budget."""


class MediaProbeFailed(MediaIngestError):
    """Required media probing failed."""


class MediaIngestCleanupFailed(MediaIngestError):
    """An ingest failure could not clean up newly written files."""


def editor_policy(file_fields: tuple[str, ...]) -> IngestPolicy:
    """Build the editor upload policy from current settings."""
    return IngestPolicy(float(appsettings.CAST_EDITOR_MEDIA_PROBE_SECONDS), file_fields)


def admin_policy(file_fields: tuple[str, ...]) -> IngestPolicy:
    """Build the admin upload policy from current settings."""
    return IngestPolicy(float(appsettings.CAST_MEDIA_PROBE_SECONDS), file_fields)


TRANSCRIPT_POLICY = IngestPolicy(probe_seconds=None, file_fields=("podlove", "dote", "vtt"))


def upload_lock_key(user: Any) -> str:
    """Return the shared per-user audio/video upload lock key."""
    return f"cast:editor-media-upload:{user.pk}"


@contextmanager
def upload_lock(user: Any, *, seconds: int | None = None) -> Iterator[None]:
    """Admit audio/video uploads per user, atomically where supported."""
    key = upload_lock_key(user)
    if directory := appsettings.CAST_MEDIA_UPLOAD_LOCK_DIR:
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Custom user PKs need not be safe path components. Keep the inode
        # stable: closing the descriptor releases the lock, never unlink it.
        filename = hashlib.sha256(key.encode()).hexdigest() + ".lock"
        with (root / filename).open("ab") as handle:
            if not locks.lock(handle, locks.LOCK_EX | locks.LOCK_NB):
                raise MediaUploadInProgress
            yield
        return

    owner = uuid.uuid4().hex
    timeout = int(appsettings.CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS if seconds is None else seconds)
    try:
        if type(caches["default"]) in ATOMIC_ADD_BACKENDS:
            admitted = cache.add(key, owner, timeout=timeout)
        else:
            warn_best_effort(logger, "Audio/video upload")
            admitted = cache.get(key) is None
            if admitted:
                cache.set(key, owner, timeout=timeout)
    except Exception:
        logger.warning("Media upload cache reservation unavailable", exc_info=True)
        raise
    if not admitted:
        raise MediaUploadInProgress
    # Django's portable cache API has no atomic compare-and-delete operation.
    # Let the lease expire: get()+delete() could delete a successor's lease.
    yield


def _delete_field_file(field: Any) -> None:
    if getattr(field, "name", ""):
        field.delete(save=False)


def cleanup_new_media_object(obj: Any, field_names: tuple[str, ...]) -> bool:
    """Remove files and a row created by an unsuccessful ingest.

    Every file is attempted. An interruption (``KeyboardInterrupt``,
    ``SystemExit``) during cleanup is logged like any failure and then re-raised
    once the remaining files were attempted, so it is never swallowed.
    """
    failed = False
    interruption: BaseException | None = None
    for field_name in field_names:
        field = getattr(obj, field_name)
        recovery_name = getattr(field, "name", "")
        try:
            _delete_field_file(field)
        except BaseException as error:
            logger.exception(
                "Media ingest cleanup failed for %s.%s; recovery storage key=%s",
                obj._meta.label,
                field_name,
                recovery_name,
            )
            failed = True
            if interruption is None and not isinstance(error, Exception):
                interruption = error
    # Keep the row as a recovery reference if any owned file could not be removed.
    if failed:
        if interruption is not None:
            raise interruption
        return False
    try:
        if getattr(obj, "pk", None) is not None:
            obj.delete()
    except BaseException as error:
        logger.exception("Media ingest cleanup failed for %s pk=%s", obj._meta.label, getattr(obj, "pk", None))
        if not isinstance(error, Exception):
            raise
        return False
    return True


def _rename_uncommitted_files(instance: Any, field_names: tuple[str, ...]) -> None:
    for field_name in field_names:
        field = getattr(instance, field_name)
        if field and not field._committed:
            field.name = fresh_file_name(field.name)


def _store_uncommitted_files(instance: Any, field_names: tuple[str, ...], stored: list[Any]) -> None:
    """Send new files to the storage and collect them in ``stored``."""
    for field_name in field_names:
        field = getattr(instance, field_name)
        if field and not field._committed:
            stored.append(field)
            field.save(field.name, field.file, save=False)


def ingest_upload(form: Any, *, policy: IngestPolicy, using: str | None = None) -> Any:
    """Persist a validated create form under the shared ingest policy.

    Audio and video files go to the storage first: a transfer can take minutes,
    SQLite lets nobody else write while a transaction is open, and the probe
    budget is meant for probing. The form has validated them already.

    Probing intentionally stays inside the transaction so the row, form-owned
    relations, and synchronous derivations either commit together or roll back.
    """
    instance = form.instance
    _rename_uncommitted_files(instance, policy.file_fields)
    _, using = normalize_model_save_arguments(instance, (), {"using": using})
    probe_budget = nullcontext() if policy.probe_seconds is None else media_probe_budget(policy.probe_seconds)
    is_replacement = instance.pk is not None
    replacement_guard: FileFieldReplacementGuard | None = None
    sent_ahead: list[Any] = []
    committed = False

    def mark_committed() -> None:
        nonlocal committed
        committed = True

    try:
        if policy.probe_seconds is not None:
            _store_uncommitted_files(instance, policy.file_fields, sent_ahead)
        with probe_budget, transaction.atomic(using=using):
            # Register before form-owned callbacks: interruptions after a successful
            # commit must not remove files now referenced by the committed row.
            transaction.on_commit(mark_committed, using=using)
            if is_replacement:
                replacement_guard = FileFieldReplacementGuard.track(instance, policy.file_fields, using=using)
            result = form.save()
            if replacement_guard is not None:
                replacement_guard.commit()
            return result
    except BaseException as exc:
        if committed:
            raise
        cleanup_interruption: BaseException | None = None
        try:
            if replacement_guard is not None:
                replacement_guard.rollback()
                cleanup_succeeded = True
            elif is_replacement:
                # Tracking failed before form.save(), so only the files sent ahead are new.
                for field in sent_ahead:
                    _delete_field_file(field)
                cleanup_succeeded = True
            else:
                cleanup_succeeded = cleanup_new_media_object(instance, policy.file_fields)
        except BaseException as cleanup_error:
            logger.exception(
                "Media ingest rollback cleanup failed for %s pk=%s",
                instance._meta.label,
                getattr(instance, "pk", None),
            )
            cleanup_succeeded = False
            if not isinstance(cleanup_error, Exception):
                cleanup_interruption = cleanup_error
        if not cleanup_succeeded:
            logger.exception(
                "Media ingest failed before cleanup completed for %s pk=%s",
                instance._meta.label,
                getattr(instance, "pk", None),
            )
            if not isinstance(exc, Exception):
                exc.add_note("Media ingest cleanup failed; inspect logged recovery storage keys.")
                raise
            if cleanup_interruption is not None:
                # An ordinary failure must not swallow an interruption of its cleanup.
                cleanup_interruption.add_note("Media ingest cleanup failed; inspect logged recovery storage keys.")
                raise cleanup_interruption from exc
            raise MediaIngestCleanupFailed("Media ingest cleanup failed.") from exc
        if isinstance(exc, (subprocess.TimeoutExpired, AudioDurationProbeTimeout)):
            raise MediaProbeTimeout("Media probing exceeded the ingest budget.") from exc
        if isinstance(exc, AudioDurationProbeError):
            raise MediaProbeFailed("Media probing failed.") from exc
        raise
