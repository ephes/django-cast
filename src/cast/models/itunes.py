import hashlib
import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import IO, Any, cast

from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import models
from django.db.models.fields.files import FieldFile
from model_utils.models import TimeStampedModel
from PIL import Image as PILImage, ImageOps

logger = logging.getLogger(__name__)

# Apple Podcasts wants the show artwork as a square JPEG or PNG of 1400 to 3000 pixels.
FEED_ARTWORK_MAX_SIZE = 3000
FEED_ARTWORK_DIRECTORY = "cast_images/itunes_artwork/feed"
FEED_ARTWORK_MAX_NAME_LENGTH = 100  # the FileField default
# Keeps generated names within FEED_ARTWORK_MAX_NAME_LENGTH: directory, stem, digest and suffix.
FEED_ARTWORK_STEM_LENGTH = 40

# Formats with an alpha channel that podcast apps can show: the file suffix and MIME type by Pillow format.
TRANSPARENT_ARTWORK_FORMATS = {
    "AVIF": (".avif", "image/avif"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
}
TRANSPARENT_ARTWORK_MIME_TYPES = dict(TRANSPARENT_ARTWORK_FORMATS.values())
TRANSPARENT_ARTWORK_MAX_BYTES = 5 * 1024 * 1024  # apps load it for every listener


def render_feed_image(source: IO[bytes]) -> bytes:
    """A square JPEG of at most FEED_ARTWORK_MAX_SIZE pixels per side; transparency becomes white."""
    with PILImage.open(source) as opened:
        image = ImageOps.exif_transpose(opened)
        side = min(image.width, image.height, FEED_ARTWORK_MAX_SIZE)
        image = ImageOps.fit(image, (side, side))
        if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = PILImage.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def transparent_artwork_suffix(source: IO[bytes]) -> str:
    """The file suffix for an original that podcast apps can show as it is, or "" if it does not qualify.

    It has to be a square of at most FEED_ARTWORK_MAX_SIZE pixels in one of
    TRANSPARENT_ARTWORK_FORMATS and really have transparent pixels. An opaque
    original offers nothing that the feed JPEG lacks.
    """
    with PILImage.open(source) as image:
        suffix, _ = TRANSPARENT_ARTWORK_FORMATS.get(image.format or "", ("", ""))
        if not suffix or image.width != image.height or image.width > FEED_ARTWORK_MAX_SIZE:
            return ""
        if not image.has_transparency_data:
            return ""
        lowest_alpha, _ = cast(tuple[int, int], image.convert("RGBA").getchannel("A").getextrema())
        return suffix if lowest_alpha < 255 else ""


def save_feed_image(content: bytes, original_name: str, storage: Storage, suffix: str = ".jpg") -> str:
    """Store an image for the feeds next to the artwork's originals and return its storage name."""
    stem = PurePosixPath(original_name).stem[:FEED_ARTWORK_STEM_LENGTH]
    digest = hashlib.sha256(content).hexdigest()[:12]
    return storage.save(
        f"{FEED_ARTWORK_DIRECTORY}/{stem}-{digest}{suffix}",
        ContentFile(content),
        max_length=FEED_ARTWORK_MAX_NAME_LENGTH,
    )


@contextmanager
def open_original(original: FieldFile) -> Iterator[IO[bytes]]:
    """Open an artwork original for reading.

    ``original`` may be a fresh upload that is not saved yet: it is read in
    place and rewound, so the upload can still be saved afterwards.
    """
    if getattr(original, "_committed", True):
        with original.storage.open(original.name or "", "rb") as source:
            yield cast(IO[bytes], source)
    else:
        original.seek(0)
        try:
            yield cast(IO[bytes], original)
        finally:
            original.seek(0)


def store_feed_image(original: FieldFile, storage: Storage) -> str:
    """Render ``original`` and store the JPEG; return its storage name, or "" if it cannot be made."""
    if not original:
        return ""
    try:
        with open_original(original) as source:
            content = render_feed_image(source)
        return save_feed_image(content, original.name or "", storage)
    except Exception:
        logger.warning("Could not make the feed JPEG of iTunes artwork %s", original.name, exc_info=True)
        return ""


def store_transparent_feed_image(original: FieldFile, storage: Storage) -> str:
    """Store a copy of a suitable transparent ``original``; return its storage name, or "" without one.

    The copy is named after its content. The original's URL may stay the same
    when an overwriting storage replaces the file, and apps and CDNs that cache
    by URL would keep showing the old cover.
    """
    try:
        with open_original(original) as source:
            suffix = transparent_artwork_suffix(source)
            if not suffix:
                return ""
            source.seek(0)
            content = source.read(TRANSPARENT_ARTWORK_MAX_BYTES + 1)
        if len(content) > TRANSPARENT_ARTWORK_MAX_BYTES:
            return ""
        return save_feed_image(content, original.name or "", storage, suffix)
    except Exception:
        logger.warning("Could not store the transparent feed image of artwork %s", original.name, exc_info=True)
        return ""


class ItunesArtWork(TimeStampedModel):  # type: ignore
    original = models.ImageField(
        upload_to="cast_images/itunes_artwork",
        height_field="original_height",
        width_field="original_width",
    )
    original_height = models.PositiveIntegerField(blank=True, null=True)
    original_width = models.PositiveIntegerField(blank=True, null=True)
    # The square JPEG that podcast feeds publish, made from ``original`` on every save that may change it.
    feed_image = models.FileField(
        upload_to=FEED_ARTWORK_DIRECTORY,
        max_length=FEED_ARTWORK_MAX_NAME_LENGTH,
        blank=True,
        default="",
        editable=False,
    )
    # An unchanged copy of a transparent original that the feeds offer in addition to ``feed_image``.
    feed_transparent_image = models.FileField(
        upload_to=FEED_ARTWORK_DIRECTORY,
        max_length=FEED_ARTWORK_MAX_NAME_LENGTH,
        blank=True,
        default="",
        editable=False,
    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Django 5.2 still accepts these options positionally.
        names = ("force_insert", "force_update", "using", "update_fields")
        if len(args) > len(names) or any(name in kwargs for name in names[: len(args)]):
            raise TypeError("ItunesArtWork.save() got too many or repeated arguments.")
        kwargs.update(zip(names, args))
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = kwargs["update_fields"] = set(update_fields)
        if update_fields is None or "original" in update_fields:
            # Rendered before the row is written, so original and feed images change in one UPDATE.
            # A new upload may keep the file name (overwriting storages), so every such save renders.
            self.feed_image = store_feed_image(self.original, self.feed_image.storage)
            # Without a JPEG the feeds publish the original itself as the standard artwork.
            self.feed_transparent_image = (
                store_transparent_feed_image(self.original, self.feed_transparent_image.storage)
                if self.feed_image
                else ""
            )
            if update_fields is not None:
                # The feeds publish the dimensions, so they have to change with the original.
                update_fields.update({"feed_image", "feed_transparent_image", "original_height", "original_width"})
        super().save(**kwargs)

    def get_feed_image_url(self) -> str:
        """URL of the feed artwork: the square JPEG, or the original if none could be made."""
        return self.feed_image.url if self.feed_image else self.original.url

    @property
    def feed_transparent_image_mime_type(self) -> str:
        """MIME type of ``feed_transparent_image``, whose suffix was chosen from the content."""
        return TRANSPARENT_ARTWORK_MIME_TYPES[PurePosixPath(self.feed_transparent_image.name or "").suffix]
