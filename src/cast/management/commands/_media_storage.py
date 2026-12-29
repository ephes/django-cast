"""Shared helpers of the media commands: the production storage, bounded reads and staging keys."""

import hashlib
import math
import re
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from time import monotonic
from typing import Any
from uuid import uuid4

from django.core.files import File
from django.core.files.storage import InvalidStorageError, Storage, storages
from django.core.management.base import CommandError

CONTENT_CHUNK_SIZE = 1024 * 1024
MAX_MEDIA_READ_BYTES = 16 * 1024**3
MAX_MEDIA_READ_SECONDS = 300
# Large objects on remote storage get more time: the per-read deadline never
# assumes a link faster than this.
MIN_MEDIA_READ_BYTES_PER_SECOND = 4 * 1024**2


class MediaReadBudgetExceeded(RuntimeError):
    """A storage stream exceeded the allotted bytes or time."""


@dataclass
class MediaReadBudget:
    """Bytes and time for one full read of one object."""

    remaining: int = field(default_factory=lambda: MAX_MEDIA_READ_BYTES)
    deadline: float = field(default_factory=lambda: monotonic() + MAX_MEDIA_READ_SECONDS)
    expected_size: int | None = None

    @classmethod
    def for_object(cls, storage: Storage, path: str) -> "MediaReadBudget":
        """A fresh budget whose deadline scales with the reported object size."""
        # Only a backend without sizes reads without an extent check; a failed lookup refuses the read.
        size_of = getattr(storage, "size", None)
        try:
            size = size_of(path) if callable(size_of) else None
        except NotImplementedError:
            size = None
        expected_size = size if type(size) is int and size >= 0 else None
        # Beyond the byte ceiling more time cannot help: such a read is refused anyway.
        scaled = min(expected_size or 0, MAX_MEDIA_READ_BYTES)
        seconds = max(MAX_MEDIA_READ_SECONDS, math.ceil(scaled / MIN_MEDIA_READ_BYTES_PER_SECOND))
        return cls(deadline=monotonic() + seconds, expected_size=expected_size)

    def check_time(self) -> None:
        if monotonic() >= self.deadline:
            raise MediaReadBudgetExceeded("media read exceeded time budget")

    def consume(self, size: int) -> None:
        self.check_time()
        self.remaining -= size
        if self.remaining < 0:
            raise MediaReadBudgetExceeded("media read exceeded byte budget")

    def read_chunk(self, stream: File) -> bytes:
        self.consume(0)  # A backend retry cannot read past an exhausted budget.
        chunk: bytes = stream.read(min(CONTENT_CHUNK_SIZE, self.remaining + 1))
        self.consume(len(chunk))
        return chunk


def temporary_refresh_path(path: str) -> str:
    return f"{path}.django-cast-refresh-{uuid4().hex}.tmp"


def is_media_staging_key(path: str) -> bool:
    return re.search(r"\.django-cast-(?:refresh|replace)-[0-9a-f]{32}(?:_[A-Za-z0-9]+)?\.tmp\Z", path) is not None


def normalized_media_key(name: str) -> str:
    """Compare storage spellings without resolving parent segments or folding case."""
    return PurePosixPath(name.replace("\\", "/")).as_posix()


def validate_media_stage_receipt(requested: str, returned: str) -> None:
    """Allow the requested key and Django's alphanumeric rename of that key."""
    if returned == requested:
        return
    # FileSystemStorage returns a normalized relative path.
    normalized = normalized_media_key(requested)
    if returned == normalized:
        return
    for key in {requested, normalized}:
        # Django's default Storage may preserve the entire compound extension.
        for extension in (".tmp", "".join(PurePosixPath(key).suffixes)):
            stem = re.escape(key.removesuffix(extension))
            if re.fullmatch(rf"{stem}_[A-Za-z0-9]+{re.escape(extension)}", returned):
                return
    raise RuntimeError(f"storage returned unowned staging key {returned}")


def has_gzip_encoding(handle: Any) -> bool:
    encoding = getattr(handle, "content_encoding", None)
    return isinstance(encoding, str) and encoding.strip().lower() == "gzip"


def is_transparently_decoded(storage: Storage, stream: Any) -> bool:
    """
    Whether an opened stream returns gzip-decoded bytes of a gzip-encoded object.

    django-storages' S3 files (``obj``) decode only on storages with ``gzip``
    enabled; Google Cloud files (``blob``) are always decoded on download.
    """
    if has_gzip_encoding(getattr(stream, "blob", None)):
        return True
    return getattr(storage, "gzip", False) is True and has_gzip_encoding(getattr(stream, "obj", None))


def bounded_media_chunks(storage: Storage, path: str, budget: MediaReadBudget) -> Generator[bytes, None, None]:
    budget.check_time()
    with storage.open(path, "rb") as in_f:
        if budget.expected_size is not None and is_transparently_decoded(storage, in_f):
            budget.expected_size = None  # The reported size is the encoded length, not the decoded bytes.
        while True:
            chunk = budget.read_chunk(in_f)
            if not chunk:
                return
            yield chunk


def content_digest(storage: Storage, path: str) -> bytes:
    budget = MediaReadBudget.for_object(storage, path)
    digest = hashlib.sha256()
    initial_remaining = budget.remaining
    for chunk in bounded_media_chunks(storage, path, budget):
        digest.update(chunk)
    count = initial_remaining - budget.remaining
    if budget.expected_size is not None and count != budget.expected_size:
        raise RuntimeError(f"media extent mismatch for {path}: read {count} bytes, expected {budget.expected_size}")
    return digest.digest()


def get_production_storage() -> Storage:
    try:
        return storages["production"]
    except InvalidStorageError as exc:
        raise CommandError("production storage not configured") from exc
