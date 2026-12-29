"""Media reads of the maintenance commands are bounded in bytes and time."""

from contextlib import contextmanager
from io import BytesIO

import pytest

from cast.management.commands import _media_storage as media
from tests.management_command_helpers import StubOverwriteStorage


def limits(mocker, *, size=6, seconds=10):
    mocker.patch.object(media, "MAX_MEDIA_READ_BYTES", size)
    mocker.patch.object(media, "MAX_MEDIA_READ_SECONDS", seconds)


class StreamStorage(StubOverwriteStorage):
    """Yields streams of the given class and records them."""

    def __init__(self, files, stream_class=BytesIO):
        super().__init__(files)
        self.stream_class = stream_class
        self.streams = []

    @contextmanager
    def open(self, name, mode):
        with self.stream_class(self._files[name]) as stream:
            self.streams.append(stream)
            yield stream


def test_digest_accepts_the_exact_byte_ceiling_and_refuses_more(mocker):
    limits(mocker, size=3)
    storage = StreamStorage({"same": b"abc", "other": b"abc", "changed": b"xyz", "large": b"abcd"})
    assert media.content_digest(storage, "same") == media.content_digest(storage, "other")
    assert media.content_digest(storage, "same") != media.content_digest(storage, "changed")
    with pytest.raises(media.MediaReadBudgetExceeded, match="byte budget"):
        media.content_digest(storage, "large")
    assert all(stream.closed for stream in storage.streams)


def test_growing_stream_has_bounded_reads(mocker):
    limits(mocker, size=7)
    reads = []

    class GrowingStream(BytesIO):
        def read(self, size):
            reads.append(size)
            assert len(reads) < 10  # also catches an unbounded implementation
            return b"x" * size

    storage = StreamStorage({"media": b"old"}, GrowingStream)
    with pytest.raises(media.MediaReadBudgetExceeded, match="byte budget"):
        media.content_digest(storage, "media")
    assert sum(reads) <= 8
    assert storage.streams[0].closed


def test_slow_read_exceeds_the_deadline_of_its_own_object(mocker):
    limits(mocker)
    now = [0.0]
    mocker.patch.object(media, "monotonic", side_effect=lambda: now[0])
    seconds = [6]

    class SlowStream(BytesIO):
        def read(self, size):
            if self.tell() == 0:
                now[0] += seconds[0]
            return super().read(size)

    storage = StreamStorage({"media": b"abc"}, SlowStream)
    # Six seconds each: the second read is not charged with the first one's time.
    assert media.content_digest(storage, "media") == media.content_digest(storage, "media")
    seconds[0] = 11
    with pytest.raises(media.MediaReadBudgetExceeded, match="time budget"):
        media.content_digest(storage, "media")
    assert storage.streams[-1].closed


def test_deadline_scales_with_reported_object_size(mocker):
    limits(mocker, size=1000, seconds=10)
    mocker.patch.object(media, "MIN_MEDIA_READ_BYTES_PER_SECOND", 1)
    mocker.patch.object(media, "monotonic", return_value=100.0)
    storage = StubOverwriteStorage({"big": b"x" * 50, "small": b"x"})
    assert media.MediaReadBudget.for_object(storage, "big").deadline == 150.0
    assert media.MediaReadBudget.for_object(storage, "small").deadline == 110.0

    # A size beyond the byte ceiling cannot buy more time than the ceiling needs.
    mocker.patch.object(media, "MAX_MEDIA_READ_BYTES", 60)
    mocker.patch.object(storage, "size", return_value=10**18)
    assert media.MediaReadBudget.for_object(storage, "big").deadline == 160.0


@pytest.mark.parametrize("reported_size", [4, 10, NotImplementedError, OSError])
def test_digest_requires_the_complete_reported_extent(mocker, reported_size):
    storage = StubOverwriteStorage({"media": b"abcdef"})
    mocker.patch.object(storage, "size", side_effect=[reported_size])
    if reported_size is NotImplementedError:
        assert media.content_digest(storage, "media")
    elif reported_size is OSError:
        with pytest.raises(OSError):
            media.content_digest(storage, "media")
        assert storage.opened == []
    else:
        with pytest.raises(RuntimeError, match=f"read 6 bytes, expected {reported_size}"):
            media.content_digest(storage, "media")


@pytest.mark.parametrize(
    "handle,gzip_storage,decoded",
    [("obj", True, True), ("obj", False, False), ("blob", False, True)],
)
@pytest.mark.parametrize("encoding", ["gzip", "identity", None])
def test_extent_check_skips_streams_decoded_from_their_stored_encoding(encoding, handle, gzip_storage, decoded):
    class Obj:
        content_encoding = encoding

    class EncodedStorage(StubOverwriteStorage):
        gzip = gzip_storage

        # Like S3/Google Cloud with gzip: size() is the stored (encoded) length, open() yields decoded bytes.
        def size(self, name):
            return super().size(name) + 20

        @contextmanager
        def open(self, name, mode):
            with super().open(name, mode) as stream:
                setattr(stream, handle, Obj())
                yield stream

    storage = EncodedStorage({"image.svg": b"<svg>new</svg>"})
    if encoding == "gzip" and decoded:
        plain = StubOverwriteStorage({"image.svg": b"<svg>new</svg>"})
        assert media.content_digest(storage, "image.svg") == media.content_digest(plain, "image.svg")
    else:
        with pytest.raises(RuntimeError, match="media extent mismatch"):
            media.content_digest(storage, "image.svg")
