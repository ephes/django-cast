import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from django.contrib.auth import get_user_model
from django.core.files import File as DjangoFile
from django.db import models, router
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel
from PIL import Image
from taggit.managers import TaggableManager
from wagtail.models import CollectionMember, PageManager
from wagtail.search import index
from wagtail.search.queryset import SearchableQuerySetMixin

from .. import appsettings
from ..media_probe import input_protocol_args, run_media_probe, shown_video_size
from ..mediahelm import is_configured

if TYPE_CHECKING:
    from .video_rendition import VideoRendition

logger = logging.getLogger(__name__)

MAX_POSTER_SIDE = 8192
MAX_POSTER_PIXELS = 16_777_216
GENERATED_POSTER_PREFIX = "poster_"
# mkstemp adds eight characters, the storage a suffix if the name is taken. Uploads through the forms and the
# API get a hyphen; older ones and those through the Django admin can look the same in rare cases.
GENERATED_POSTER_NAME = re.compile(GENERATED_POSTER_PREFIX + r"[a-z0-9_]{8}(_[A-Za-z0-9]+)?\.jpg")


@dataclass(frozen=True)
class PlayableVideo:
    """What a page offers to its visitors."""

    url: str
    mime_type: str
    # Known for a converted version.
    width: int | None = None
    height: int | None = None

    @property
    def layout_width(self) -> int | None:
        """The width in the page if there is enough space: the themes show a video at most 800 pixels high."""
        if not self.width or not self.height:
            return None
        return round(self.width * min(1, 800 / self.height))


def videos_to_prefetch() -> str:
    """Name what a list of posts loads at once, so that no video needs a query of its own."""
    return "videos__renditions" if is_configured() else "videos"


class VideoQuerySet(SearchableQuerySetMixin, models.QuerySet):
    pass


def get_video_dimensions(lines: list[str]) -> tuple[int | None, int | None]:
    """Read the first selected video stream from ffprobe JSON lines."""
    try:
        data = json.loads("\n".join(lines))
    except ValueError:
        return None, None
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        return None, None
    stream = next((item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"), None)
    size = shown_video_size(stream) if stream is not None else None
    if size is None or max(size) > MAX_POSTER_SIDE or size[0] * size[1] > MAX_POSTER_PIXELS:
        return None, None
    return size


class Video(CollectionMember, index.Indexed, TimeStampedModel):
    """Represents an uploaded video file with automatic poster frame extraction.

    Uses FFmpeg/FFprobe for poster generation and dimension detection.
    Videos belong to Wagtail collections and are user-owned.
    """

    # Null once the account is deleted: the media stays and nobody owns it.
    user = models.ForeignKey(get_user_model(), on_delete=models.SET_NULL, null=True, blank=True)
    title = models.CharField(_("title"), default="", max_length=255)
    original = models.FileField(_("original"), upload_to="cast_videos/")
    poster = models.ImageField(_("poster"), upload_to="cast_videos/poster/", null=True, blank=True)
    poster_seconds = models.FloatField(_("poster seconds"), default=1)

    post_context_key = "video"
    calc_poster = True

    admin_form_fields = ("title", "original", "poster", "tags")
    objects: PageManager["Video"] = VideoQuerySet.as_manager()
    tags = TaggableManager(help_text=None, blank=True, verbose_name=_("tags"))

    search_fields = CollectionMember.search_fields + [
        index.SearchField("title", boost=10),
        index.RelatedFields(
            "tags",
            [
                index.SearchField("name", boost=10),
            ],
        ),
        index.FilterField("user"),
    ]

    class Meta:
        permissions = (("choose_video", "Can choose video"),)

    @property
    def filename(self) -> str:
        return Path(self.original.name or "").name

    @property
    def type(self) -> str:
        return "video"

    @staticmethod
    def _get_video_dimensions(video_url: str) -> tuple[int | None, int | None]:
        ffprobe_cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=codec_type,width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
            "-of",
            "json",
            *input_protocol_args(video_url),
            "-i",
            str(video_url),
        ]
        result = run_media_probe(ffprobe_cmd, timeout=30).stdout
        lines = result.decode("utf8").split("\n")
        return get_video_dimensions(lines)

    def _create_poster(self) -> None:
        """Moved into own method to make it mockable in tests."""
        fp, tmp_path = tempfile.mkstemp(prefix=GENERATED_POSTER_PREFIX, suffix=".jpg")
        try:
            os.close(fp)
            logger.info("video=%s poster phase=probe", self.pk)
            video_url = self.original.url
            if not video_url.startswith("http"):
                video_url = self.original.path
            width, height = self._get_video_dimensions(video_url)
            if width is None or height is None:
                logger.info("video=%s poster phase=probe result=dimensions-unavailable", self.pk)
                return
            poster_cmd = [
                "ffmpeg",
                # Keep diagnostics well below the captured stderr limit.
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-ss",
                str(self.poster_seconds),
                *input_protocol_args(video_url),
                "-i",
                str(video_url),
                "-vframes",
                "1",
                "-y",
                "-f",
                "image2",
                "-s",
                f"{width}x{height}",
                tmp_path,
            ]
            logger.info("video=%s poster phase=extract", self.pk)
            run_media_probe(poster_cmd, timeout=30)
            # ffmpeg can exit successfully without writing a frame to the staged file.
            with Image.open(tmp_path, formats=("JPEG",)) as frame:
                frame.load()
            name = os.path.basename(tmp_path)
            with open(tmp_path, "rb") as tmp_file:
                self.poster.save(name, DjangoFile(tmp_file), save=False)
        finally:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
        logger.info("video=%s poster phase=store result=success", self.pk)

    def create_poster(self, *, raise_errors: bool = False) -> None:
        """Create the poster if it is missing and wanted.

        A failure is only logged by default, so an upload still succeeds without
        a poster. With ``raise_errors`` the exception reaches the caller.
        """
        if self.poster or not self.calc_poster:
            # poster is not null
            logger.info("video=%s poster phase=admission result=skipped", self.pk)
        else:
            try:
                self._create_poster()
            except Exception as exc:
                category = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "generation-failed"
                logger.info("video=%s poster phase=generation result=%s", self.pk, category)
                if raise_errors:
                    raise

    def publish_missing_poster(self) -> None:
        """Publish only this attempt's poster if its source generation is current.

        Storage names identify generations: consumers must replace originals
        through storage's unique-name policy, rather than overwrite bytes in place.
        """
        expected = {"original": self.original.name, "poster": self.poster.name, "poster_seconds": self.poster_seconds}
        using = self._state.db or router.db_for_write(type(self), instance=self)
        try:
            self.create_poster(raise_errors=True)
            if self.calc_poster and not self.poster:
                raise RuntimeError("no poster was created")
            if self.poster.name == expected["poster"]:
                return
            if (
                not type(self)
                .objects.using(using)
                .filter(pk=self.pk, **expected)
                .update(poster=self.poster.name, modified=timezone.now())
            ):
                raise RuntimeError("video poster generation changed; retry")
        except BaseException as error:
            name = self.poster.name
            if name and name != expected["poster"]:
                try:
                    # Never retire an editor's object or a published object.
                    if not type(self).objects.using(using).filter(poster=name).exists():
                        self.poster.storage.delete(name)
                except BaseException:
                    error.add_note("Could not retire the staged video poster")
            raise

    def get_all_paths(self) -> set[str]:
        paths = set()
        if self.original.name:
            paths.add(self.original.name)
        if self.poster.name:
            paths.add(self.poster.name)
        return paths

    def get_mime_type(self) -> str:
        ending = (self.original.name or "").split(".")[-1].lower()
        return {
            "mp4": "video/mp4",
            "mov": "video/quicktime",
            "avi": "video/x-msvideo",
        }.get(ending, "video/mp4")

    @property
    def web_rendition(self) -> "VideoRendition | None":
        """The converted version or the state of its conversion, if this site converts videos."""
        if not is_configured():
            return None
        from .video_rendition import VideoRendition

        return next((rendition for rendition in self.renditions.all() if rendition.name == VideoRendition.WEB), None)

    def playable(self) -> PlayableVideo | None:
        """The converted version of the current file, else the original if everybody may have it."""
        rendition = self.web_rendition
        if rendition is not None and rendition.file and rendition.source_name == self.original.name:
            return PlayableVideo(rendition.file.url, "video/mp4", rendition.width, rendition.height)
        if appsettings.CAST_VIDEO_ORIGINAL_ACCESS == "public":
            return PlayableVideo(self.original.url, self.get_mime_type())
        return None

    def save(self, *args: Any, **kwargs: Any) -> Optional["Video"]:  # type: ignore[override]
        generate_poster = kwargs.pop("poster", None)
        if generate_poster:
            from cast.media_derivation import save_video_with_derivations

            return save_video_with_derivations(self, *args, generate_poster=generate_poster, **kwargs)
        return super().save(*args, **kwargs)
