import json
import logging
import re
import subprocess
from collections.abc import Iterable
from copy import deepcopy
from datetime import time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Protocol, TypeGuard

from django.contrib.auth import get_user_model
from django.core.files.storage import Storage
from django.db import DatabaseError, models, router, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel
from taggit.managers import TaggableManager
from wagtail.models import CollectionMember, PageManager
from wagtail.search import index
from wagtail.search.queryset import SearchableQuerySetMixin

from ..file_replacement import claim_row_write
from ..media_derivation import normalize_model_save_arguments
from ..media_probe import input_protocol_args, is_http_media_url, run_media_probe
from .contributors import ContributorVoiceReference

if TYPE_CHECKING:
    from .pages import Episode

logger = logging.getLogger(__name__)

_SAVE_OPTION_UNSET = object()


def format_chapter_start(start: time) -> str:
    """Format an elapsed chapter start without losing stored precision."""
    if not start.microsecond:
        return start.isoformat(timespec="seconds")
    if start.microsecond % 1000 == 0:
        return start.isoformat(timespec="milliseconds")
    return start.isoformat(timespec="microseconds")


class AudioDurationProbeError(Exception):
    """Raised when required audio duration probing fails."""


class AudioDurationProbeTimeout(AudioDurationProbeError):
    """Raised when required audio duration probing exceeds its timeout/budget."""


class AudioQuerySet(SearchableQuerySetMixin, models.QuerySet):
    pass


class FileField(Protocol):
    """Just to make mypy happy about field.url and field.path"""

    file: object
    name: str
    storage: Storage
    url: str
    path: str


class Audio(CollectionMember, index.Indexed, TimeStampedModel):  # type: ignore[django-manager-missing]
    """Represents an audio file with support for multiple formats (MP3, M4A, OGA, OPUS).

    Provides automatic duration detection via FFprobe, chapter mark associations,
    transcript linking, and Podlove Web Player integration for podcast episodes.
    """

    class TranscriptDiarizationMode(models.TextChoices):
        INHERIT = "inherit", _("Inherit")
        ENABLED = "enabled", _("Enabled")
        DISABLED = "disabled", _("Disabled")

    # Null once the account is deleted: the media stays and nobody owns it.
    user = models.ForeignKey(get_user_model(), on_delete=models.SET_NULL, null=True, blank=True)
    duration = models.DurationField(_("duration"), null=True, blank=True)
    title = models.CharField(_("title"), max_length=255, null=True, blank=True)
    subtitle = models.CharField(_("subtitle"), max_length=512, null=True, blank=True)
    transcript_diarization_mode = models.CharField(
        _("transcript diarization mode"),
        max_length=16,
        choices=TranscriptDiarizationMode.choices,
        default=TranscriptDiarizationMode.INHERIT,
        help_text=_(
            "Controls speaker diarization for transcript generation and public speaker-label display for this "
            "audio. Disabling keeps transcript text and timestamps, hides any stored speaker labels publicly, and "
            "future generations will not request speaker diarization. This audio transcript may be shared by "
            "multiple episodes."
        ),
    )

    m4a = models.FileField("M4A", upload_to="cast_audio/", null=True, blank=True)
    mp3 = models.FileField("MP3", upload_to="cast_audio/", null=True, blank=True)
    oga = models.FileField("OGA", upload_to="cast_audio/", null=True, blank=True)
    opus = models.FileField("Opus", upload_to="cast_audio/", null=True, blank=True)

    data = models.JSONField("Metadata", blank=True, default=dict)
    # When the recording was replaced after the chapter marks were made. Empty while they fit.
    chapters_outdated_since = models.DateTimeField(null=True, blank=True, editable=False)

    mime_lookup: dict[str, str] = {
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "oga": "audio/ogg",
        "opus": "audio/opus",
    }
    audio_formats: list[str] = list(mime_lookup.keys())
    title_lookup: dict[str, str] = {key: f"Audio {key.upper()}" for key in audio_formats}
    # Voice samples whose approval the last save of the files withdrew; not a database field.
    voice_samples_to_review: int = 0
    # Whether the last save of the files brought another recording; not a database field.
    recording_replaced: bool = False

    admin_form_fields: tuple[str, ...] = (
        "title",
        "subtitle",
        "transcript_diarization_mode",
        "m4a",
        "mp3",
        "oga",
        "opus",
        "tags",
    )

    search_fields = CollectionMember.search_fields + [
        index.SearchField("title", partial_match=True, boost=10),
        index.SearchField("subtitle", partial_match=True, boost=5),
        index.RelatedFields(
            "tags",
            [
                index.SearchField("name", partial_match=True, boost=10),
            ],
        ),
        index.FilterField("user"),
    ]

    objects: PageManager["Audio"] = AudioQuerySet.as_manager()
    episodes: models.QuerySet["Episode"]  # mypy needs this
    tags = TaggableManager(help_text=None, blank=True, verbose_name=_("tags"))

    class Meta:
        ordering = ("-created",)
        permissions = (("choose_audio", "Can choose audio"),)

    @property
    def uploaded_audio_files(self) -> Iterable[tuple[str, FileField]]:
        for name in self.audio_formats:
            field = getattr(self, name)
            if field.name is not None and len(field.name) > 0:
                yield name, field

    @property
    def file_formats(self) -> str:
        return " ".join([n for n, f in self.uploaded_audio_files])

    @property
    def named_files(self) -> list[tuple[str, FileField]]:
        """Every uploaded file with its name, without the upload directory."""
        return [(Path(field.name).name, field) for _, field in self.uploaded_audio_files]

    def get_audio_file_names(self) -> set[str]:
        audio_file_names = set()
        for audio_format, field in self.uploaded_audio_files:
            audio_file_names.add(Path(field.name).stem)
        return audio_file_names

    @property
    def name(self) -> str:
        if self.title is not None:
            return self.title
        return ",".join([_ for _ in self.get_audio_file_names()])

    def __str__(self) -> str:
        return f"{self.pk} - {self.name}"

    def get_all_paths(self) -> set[str]:
        paths = set()
        for name, field in self.uploaded_audio_files:
            paths.add(field.name)
        return paths

    @staticmethod
    def _get_audio_duration(audio_url: str | Path) -> timedelta:
        # Taken from: http://trac.ffmpeg.org/wiki/FFprobeTips
        cmd = [
            "ffprobe",
            "-v",
            "0",
            "-print_format",
            "json",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            *input_protocol_args(audio_url),
            str(audio_url),
        ]
        result = run_media_probe(cmd, timeout=30).stdout.decode().strip()
        if re.fullmatch(r"[0-9]+\.[0-9]+", result) is None:
            raise ValueError(f"Could not parse duration: {result}")
        seconds = Decimal(result)
        if seconds > Decimal("9223372036854.775807"):
            raise ValueError("Audio duration exceeds signed 64-bit microsecond storage")
        with localcontext() as context:
            context.prec = 30
            rounded = seconds.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
            return timedelta(microseconds=int(rounded * 1_000_000))

    def create_duration(self) -> None:
        for _name, field in self.uploaded_audio_files:
            try:
                url = getattr(field, "url", None)
                if url is None:
                    continue
                audio_source = url if is_http_media_url(url) else getattr(field, "path", None)
                if audio_source is not None:
                    self.duration = self._get_audio_duration(audio_source)
                    break
            except NotImplementedError:
                continue
            except subprocess.TimeoutExpired as exc:
                raise AudioDurationProbeTimeout("Audio duration probing timed out.") from exc
            except (subprocess.CalledProcessError, OSError, ValueError) as exc:
                raise AudioDurationProbeError("Audio duration probing failed.") from exc

    @property
    def audio(self) -> list[dict[str, str]]:
        items = []
        for name, field in self.uploaded_audio_files:
            if not hasattr(field, "url"):
                continue
            items.append(
                {
                    "url": field.url,  # type: ignore
                    "mimeType": self.mime_lookup[name],
                    "size": str(self.get_file_size(name)),
                    "title": str(self.title_lookup[name]),
                }
            )
        return items

    def _ordered_chaptermarks(self) -> list["ChapterMark"]:
        return sorted(self.chaptermarks.all(), key=lambda mark: mark.start)

    @property
    def chapters(self) -> list[dict[str, str | None]]:
        items = []
        # chapter marks have to be ordered by start for
        # podlove web player - dunno why, 2019-04-19 jochen
        for chapter in self._ordered_chaptermarks():
            items.append(
                {
                    "start": format_chapter_start(chapter.start),
                    "title": chapter.title,
                    "href": chapter.link,  # could be None
                    "image": chapter.image,  # could be None
                }
            )
        return items

    @property
    def chapters_as_text(self) -> str:
        chaptermarks = []
        for mark in self._ordered_chaptermarks():
            chaptermarks.append(f"{mark.start} {mark.title}")
        return "\n".join(chaptermarks)

    @staticmethod
    def clean_ffprobe_chaptermarks(ffprobe_data: object) -> list[dict[str, str]]:
        cleaned: list[dict[str, str]] = []
        if not isinstance(ffprobe_data, dict):
            return cleaned
        chapters = ffprobe_data.get("chapters", [])
        if not isinstance(chapters, list):
            return cleaned
        for item in chapters:
            if not isinstance(item, dict):
                continue
            start = item.get("start_time")
            tags = item.get("tags", {})
            title = tags.get("title") if isinstance(tags, dict) else None
            if not isinstance(start, str) or not isinstance(title, str):
                continue
            title = title.strip()
            if not title:
                continue
            cleaned.append({"start": start, "title": title})
        return cleaned

    def get_chaptermark_data_from_file(self, audio_format: str) -> list[dict[str, str]]:
        file_field = getattr(self, audio_format)
        try:
            url = file_field.url
        except ValueError:
            return []
        if not is_http_media_url(url):
            # use path from local filesystem
            url = file_field.path
        command = [
            "ffprobe",
            *input_protocol_args(url),
            "-i",
            str(url),
            "-print_format",
            "json",
            "-show_chapters",
            "-loglevel",
            "error",
        ]
        ffprobe_data = json.loads(run_media_probe(command).stdout)
        return self.clean_ffprobe_chaptermarks(ffprobe_data)

    def set_episode_id(self, episode_id: int) -> None:
        """Set the episode id for this audio file to be able to return audio.episode_url in api."""
        self._episode_id = episode_id

    def get_episode(self, episode_id: int | None = None) -> Optional["Episode"]:
        episodes = self.episodes.all()
        if episode_id is not None:
            episodes = episodes.filter(pk=episode_id)
        episodes = list(episodes)  # type: ignore
        if len(episodes) == 1:
            return episodes[0]
        return None

    @property
    def episode_url(self) -> str | None:
        """Return the url to the episode this audio file belongs to."""
        episode_id = None
        if hasattr(self, "_episode_id"):
            episode_id = self._episode_id
        episode = self.get_episode(episode_id)
        if episode is not None:
            return episode.full_url
        return None

    def get_podlove_url(self, post_pk: int) -> str:
        return reverse("cast:api:audio_podlove_detail", kwargs={"pk": self.pk, "post_id": post_pk})

    @property
    def duration_str(self) -> str:
        if self.duration is None:
            return ""
        # Total hours, never "1 day, ..." -- itunes:duration needs H:MM:SS.
        total_seconds = int(self.duration.total_seconds())
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"

    def size_to_metadata(self) -> None:
        sizes = self.data.setdefault("size", {})
        names = self.data.setdefault("size_file_names", {})
        for audio_format in self.audio_formats:
            sizes.pop(audio_format, None)
            names.pop(audio_format, None)
            field = getattr(self, audio_format)
            if not field:
                continue
            try:
                sizes[audio_format] = field.size
                names[audio_format] = field.name
            except (OSError, ValueError):
                # Missing/unreadable current files must retire their previous size.
                pass

    def refresh_file_size_cache(self, *, using: str | None = None) -> bool:
        """Probe file sizes and merge only the probed size keys into the stored row.

        Storage is probed before the row lock. Under the lock, only formats whose
        stored file name still equals the probed name get new size keys; titles,
        replaced files and other metadata saved meanwhile are left untouched.
        Returns whether the stored metadata changed.
        """
        probes: dict[str, tuple[str, int | None]] = {}
        for audio_format in self.audio_formats:
            field = getattr(self, audio_format)
            size: int | None = None
            if field:
                try:
                    size = field.size
                except (OSError, ValueError):
                    # Missing/unreadable current files must retire their previous size.
                    size = None
            probes[audio_format] = (field.name or "" if field else "", size)
        using = using or router.db_for_write(Audio, instance=self)
        with transaction.atomic(using=using):
            rows = Audio.objects.using(using).filter(pk=self.pk)
            # Lock the row before reading, like ChapterMarkManager.sync_chaptermarks.
            if not rows.update(title=models.F("title")):
                raise Audio.DoesNotExist
            current = rows.values(*self.audio_formats, "data").get()
            stored_data = current["data"] if isinstance(current["data"], dict) else {}
            data = deepcopy(stored_data)
            sizes, names = (dict(metadata) for metadata in self._size_metadata(data))
            data["size"], data["size_file_names"] = sizes, names
            for audio_format, (name, size) in probes.items():
                if (current[audio_format] or "") != name:
                    continue  # replaced meanwhile; the replacing save owns that size
                sizes.pop(audio_format, None)
                names.pop(audio_format, None)
                if name and size is not None:
                    sizes[audio_format] = size
                    names[audio_format] = name
            changed = data != stored_data
            if changed:
                rows.update(data=data, modified=timezone.now())
        self.data = data
        return changed

    @staticmethod
    def _size_metadata(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        sizes, names = data.get("size"), data.get("size_file_names")
        return sizes if isinstance(sizes, dict) else {}, names if isinstance(names, dict) else {}

    @staticmethod
    def _valid_file_size(size: object) -> TypeGuard[int]:
        return isinstance(size, int) and not isinstance(size, bool) and size >= 0

    @classmethod
    def _cached_file_size(
        cls, sizes: dict[str, Any], names: dict[str, Any], audio_format: str, file_name: str
    ) -> int | None:
        size = sizes.get(audio_format)
        if names.get(audio_format) == file_name and cls._valid_file_size(size):
            return size
        return None

    def get_file_size(self, audio_format: str) -> int:
        """Return a size bound to the current file name, without I/O on a cache hit.

        A miss reads the size from storage once and remembers it with the file name,
        so the next feed render or player request does not ask the storage again.
        Sizes cached before they were bound to file names heal on first use.
        """
        file_field = getattr(self, audio_format)
        if not file_field:
            return 0
        if not getattr(file_field, "_committed", True):
            # A pending upload reports its own byte count; it is neither looked up
            # in nor written to the cache, which describes the stored file.
            try:
                return file_field.size
            except (OSError, ValueError):
                return 0
        sizes, names = self._size_metadata(self.data)
        cached_size = self._cached_file_size(sizes, names, audio_format, file_field.name)
        if cached_size is not None:
            return cached_size
        try:
            size = file_field.size
        except (OSError, ValueError):
            return 0
        if not self._valid_file_size(size):
            return 0
        self._remember_file_size(audio_format, file_field.name, size)
        return size

    def _remember_file_size(self, audio_format: str, file_name: str, size: int) -> None:
        """Cache one storage-read size for the file name it was read from.

        The database write runs after the surrounding transaction commits, in its
        own short transaction on the database the audio was loaded from (skipped
        when the router sends writes elsewhere, e.g. a read replica), so it can
        neither fail nor lock rows for the request that rendered the feed. It only
        writes while the row is unchanged since this instance was loaded or saved
        (same ``modified`` revision, so no derivation ran in between), still holds
        that file name and has no size bound to it yet. A row locked by another
        transaction is skipped instead of waited for. The write keeps the other
        metadata and sends no save signals. A skipped or failed write only costs
        the cache; the size is read from storage again next time.
        """
        sizes, names = self._size_metadata(self.data)
        self.data["size"] = {**sizes, audio_format: size}
        self.data["size_file_names"] = {**names, audio_format: file_name}
        using, pk, revision = self._state.db, self.pk, self.modified
        if pk is None or using is None or revision is None:
            return
        if router.db_for_write(Audio, instance=self) != using:
            return  # Read from a replica (or routed elsewhere): never redirect the write.
        connection = transaction.get_connection(using)
        if not connection.in_atomic_block and not connection.get_autocommit():
            return  # Manual transaction management: no commit callback available.

        def store() -> None:
            try:
                with transaction.atomic(using=using):
                    rows = Audio.objects.using(using).filter(pk=pk, modified=revision, **{audio_format: file_name})
                    stored = rows.select_for_update(skip_locked=True).values_list("data", flat=True).first()
                    if not isinstance(stored, dict):
                        return
                    sizes, names = self._size_metadata(stored)
                    if self._cached_file_size(sizes, names, audio_format, file_name) is not None:
                        return
                    stored["size"] = {**sizes, audio_format: size}
                    stored["size_file_names"] = {**names, audio_format: file_name}
                    rows.update(data=stored)
            except DatabaseError:
                logger.warning("Could not cache the %s file size of audio %s", audio_format, pk, exc_info=True)

        transaction.on_commit(store, using=using, robust=True)

    def save(self, *args: Any, **kwargs: Any) -> None:
        duration = kwargs.pop("duration", _SAVE_OPTION_UNSET)
        cache_file_sizes = kwargs.pop("cache_file_sizes", _SAVE_OPTION_UNSET)
        if duration is not _SAVE_OPTION_UNSET or cache_file_sizes is not _SAVE_OPTION_UNSET:
            generate_duration = True if duration is _SAVE_OPTION_UNSET else bool(duration)
            should_cache_file_sizes = True if cache_file_sizes is _SAVE_OPTION_UNSET else bool(cache_file_sizes)
            if not generate_duration and not should_cache_file_sizes:
                self._save_and_review_voice_samples(*args, **kwargs)
                return
            from cast.media_derivation import save_audio_with_derivations

            save_audio_with_derivations(
                self,
                *args,
                generate_duration=generate_duration,
                cache_file_sizes=should_cache_file_sizes,
                **kwargs,
            )
            return
        self._save_and_review_voice_samples(*args, **kwargs)

    def _save_and_review_voice_samples(self, *args: Any, **kwargs: Any) -> None:
        """Save the row and take care of what was made from the recording before, if an audio file changed.

        A source-range sample only stores times, so in another cut it points at
        other speech. It needs a new approval when a stored file is replaced, or
        when Voxhelm would get another file than before.

        A transcription ends only if the file it works with is gone: otherwise the
        words of the old recording would end up at the new one.

        A finished transcript and the chapter marks stay as they are, because the new cut is often
        nearly the same and somebody may have corrected them by hand. They are marked as outdated
        until an editor decides.
        """
        kwargs, using = normalize_model_save_arguments(self, args, kwargs)
        update_fields = kwargs.get("update_fields")
        unsaved = self.get_deferred_fields()
        saved_formats = [
            name
            for name in self.audio_formats
            if name not in unsaved and (update_fields is None or name in update_fields)
        ]
        if self.pk is None or not saved_formats:
            super().save(**kwargs)
            return
        self.voice_samples_to_review = 0
        self.recording_replaced = False
        with transaction.atomic(using=using):
            # The same row lock as sample creation from a transcript, so that a
            # concurrent approval is either withdrawn here or refused there.
            claim_row_write(Audio, self.pk, using=using)
            before = Audio.objects.using(using).filter(pk=self.pk).values(*self.audio_formats).first()
            # A storage may overwrite a file under its old name.
            uploads = {name for name in saved_formats if not getattr(self, name)._committed}
            super().save(**kwargs)
            if before is None:
                return
            after = before | {name: getattr(self, name).name for name in saved_formats}
            source = next((name for name in self.audio_formats if before[name]), None)
            if source is not None and (source in uploads or before[source] != after[source]):
                from .transcript_generation import end_generation_of_replaced_audio

                end_generation_of_replaced_audio(self, using=using)
            replaced = any(
                before[name] and after[name] and (name in uploads or before[name] != after[name])
                for name in saved_formats
            )
            if replaced or self._source_file_name(before) != self._source_file_name(after):
                self.voice_samples_to_review = (
                    ContributorVoiceReference.objects.using(using)
                    .approved()
                    .filter(source_audio_id=self.pk, start_seconds__isnull=False)
                    .update(status=ContributorVoiceReference.Status.PENDING)
                )
            # After the end of a transcription, whose lock keeps its transcript from arriving in between.
            if uploads or before != after:
                self._mark_outdated(before, after, uploads, using=using)

    def _mark_outdated(self, before: dict[str, Any], after: dict[str, Any], uploads: set[str], *, using: str) -> None:
        """Note that the transcript and the chapter marks were made from another recording."""
        from .transcript import Transcript

        transcripts = Transcript.objects.using(using).filter(audio_id=self.pk)
        has_chapters = self.chaptermarks.using(using).exists()
        if not (has_chapters or transcripts.exists()) or not self._is_other_recording(before, after, uploads):
            return
        self.recording_replaced = True
        now = timezone.now()
        transcripts.update(outdated_since=now)
        # The cache holds ``None`` once somebody has asked for a transcript that does not exist.
        if (transcript := self._state.fields_cache.get("transcript")) is not None:
            transcript.outdated_since = now
        if has_chapters:
            Audio.objects.using(using).filter(pk=self.pk).update(chapters_outdated_since=now)
            self.chapters_outdated_since = now

    def _is_other_recording(self, before: dict[str, Any], after: dict[str, Any], uploads: set[str]) -> bool:
        """Whether a file has other content than before, or no file is left of those before.

        A file that is added next to others counts as another format of the same recording.
        """
        kept = [name for name in self.audio_formats if before[name] and after[name]]
        if not kept:
            return any(before.values())
        return any(
            (name in uploads or before[name] != after[name])
            and not self._is_same_file(name, before[name], after[name])
            for name in kept
        )

    def _is_same_file(self, audio_format: str, old_name: str, new_name: str) -> bool:
        """Whether somebody uploaded the same file again. Reads the files only if they have the same size."""
        if old_name == new_name:
            return False  # The storage has overwritten the old one, so nobody can tell.
        storage = getattr(self, audio_format).storage
        try:
            if storage.size(old_name) != storage.size(new_name):
                return False
            with storage.open(old_name, "rb") as old, storage.open(new_name, "rb") as new:
                return all(ours == theirs for ours, theirs in zip_longest(old.chunks(), new.chunks()))
        except Exception:
            # Storage backends have their own errors, and a needless question is better than a wrong transcript.
            logger.warning("Could not compare the %s files of audio %s", audio_format, self.pk, exc_info=True)
            return False

    @classmethod
    def _source_file_name(cls, names: dict[str, Any]) -> str:
        """The file Voxhelm gets: the first one in the order of ``audio_formats``."""
        return next((names[name] for name in cls.audio_formats if names[name]), "")


def sync_chapter_marks(
    from_database: list["ChapterMark"], from_cms: list["ChapterMark"]
) -> tuple[list["ChapterMark"], list["ChapterMark"], list["ChapterMark"]]:
    start_from_database = {cm.start: cm for cm in from_database}
    start_from_cms = {cm.start for cm in from_cms}
    to_add, to_update = [], []
    for cm in from_cms:
        if cm.start not in start_from_database:
            to_add.append(cm)
        else:
            cm_from_db = start_from_database[cm.start]
            if cm.has_changed(cm_from_db):
                # A separate instance keeps the stored pk off the caller's input.
                to_update.append(
                    ChapterMark(
                        pk=cm_from_db.pk,
                        audio_id=cm.audio_id,
                        start=cm.start,
                        title=cm.title,
                        link=cm.link,
                        image=cm.image,
                    )
                )
    to_remove = [cm for cm in from_database if cm.start not in start_from_cms]
    return to_add, to_update, to_remove


class ChapterMarkManager(models.Manager):
    @staticmethod
    def sync_chaptermarks(
        audio: Audio,
        from_cms: list["ChapterMark"],
        *,
        update_urls: bool = True,
        using: str | None = None,
        fit_recording: bool = False,
    ) -> None:
        """Store exactly these chapter marks.

        They count as made for the current recording if a time differs from the stored ones,
        or if the caller knows it (``fit_recording``). Other titles alone say nothing about the times.
        """
        # Persist separate instances: a rolled-back write must not leave pks,
        # normalized starts or stored URLs on the caller's (retryable) inputs.
        start_field = ChapterMark._meta.get_field("start")
        pending: list[ChapterMark] = []
        starts = set()
        for cm in from_cms:
            if cm.audio_id != audio.pk:
                raise ValueError("Chapter marks must belong to the synchronized audio")
            start = start_field.to_python(cm.start)
            if start in starts:
                raise ValueError("Duplicate chapter start")
            starts.add(start)
            pending.append(ChapterMark(audio_id=audio.pk, start=start, title=cm.title, link=cm.link, image=cm.image))
        using = using or router.db_for_write(Audio, instance=audio)
        with transaction.atomic(using=using):
            # A no-op UPDATE takes a row lock on PostgreSQL and a write lock on
            # SQLite *before* reading chapters, avoiding a deferred lock upgrade.
            if not Audio.objects.using(using).filter(pk=audio.pk).update(title=models.F("title")):
                raise Audio.DoesNotExist
            from_db = list(ChapterMark.objects.using(using).filter(audio_id=audio.pk))
            if not update_urls:
                by_start = {cm.start: cm for cm in from_db}
                for cm in pending:
                    if cm.start in by_start:
                        cm.link, cm.image = by_start[cm.start].link, by_start[cm.start].image
            to_add, to_update, to_remove = sync_chapter_marks(from_db, pending)
            for cm in to_add + to_update:
                cm.save(using=using)
            for cm in to_remove:
                cm.delete(using=using)
            fit_recording = fit_recording or bool(to_add or to_remove)
            if fit_recording:
                Audio.objects.using(using).filter(pk=audio.pk).update(chapters_outdated_since=None)
        if fit_recording:
            audio.chapters_outdated_since = None


class ChapterMark(models.Model):
    """A navigable chapter marker within an audio file.

    Each mark has a start time, title, and optional link and image URL.
    Unique together on (audio, start). Queries typically order by start time.
    """

    audio = models.ForeignKey(Audio, on_delete=models.CASCADE, related_name="chaptermarks")
    start = models.TimeField(_("Start time of chaptermark"))
    title = models.CharField(max_length=255)
    link = models.URLField(max_length=2000, null=True, blank=True)
    image = models.URLField(max_length=2000, null=True, blank=True)

    objects = ChapterMarkManager()

    class Meta:
        unique_together = (("audio", "start"),)

    def __str__(self) -> str:
        return f"{self.pk} {self.start} {self.title}"

    def has_changed(self, other: "ChapterMark") -> bool:
        return any(
            (getattr(self, field) or "") != (getattr(other, field) or "") for field in ("title", "link", "image")
        )

    @property
    def original_line(self) -> str:
        link = ""
        if self.link is not None:
            link = self.link
        image = ""
        if self.image is not None:
            image = self.image
        return f"{self.start} {self.title} {link} {image}"
