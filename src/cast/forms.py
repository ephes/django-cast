"""Forms for managing cast media, chapter marks, transcripts, and themes.

Provides model forms for Audio, Video, and Transcript CRUD in the Wagtail
admin, chapter mark parsing and validation, a theme selection form, and
a search form that rejects empty queries.
"""

import codecs
import io
import json
import logging
import math
import subprocess
from datetime import time
from pathlib import Path
from typing import IO, Any, NoReturn, cast

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.forms.models import modelform_factory
from django.utils.translation import gettext_lazy as _
from wagtail.admin import widgets
from wagtail.admin.forms.collections import BaseCollectionMemberForm, collection_member_permission_formset_factory
from wagtail.admin.forms.search import SearchForm

from . import appsettings
from .media_derivation import (
    save_audio_with_derivations,
    save_transcript_with_derivations,
    save_video_with_derivations,
)
from .media_permissions import audio_permission_policy, transcript_permission_policy, video_permission_policy
from .media_validation import (
    audio_format_of_name,
    validate_audio_upload,
    validate_transcript_extension,
    validate_transcript_upload,
    validate_video_upload,
)
from .models import (
    Audio,
    ChapterMark,
    Contributor,
    Episode,
    EpisodeContributor,
    Transcript,
    TranscriptSpeakerMapping,
    Video,
    get_template_base_dir_choices,
)
from .models.contributors import ContributorVoiceReference
from .models.video import GENERATED_POSTER_NAME
from .transcripts import known_speakers, parsing
from .transcripts.corrections import STATE_APPROVED, STATE_REJECTED
from .transcripts.dote import dote_timestamp_to_ms
from .transcripts.known_speakers import (
    KNOWN_SPEAKER_DECISION_APPROVE,
    KNOWN_SPEAKER_DECISION_CORRECT,
    KNOWN_SPEAKER_DECISION_REJECT,
    KNOWN_SPEAKER_EDITOR_DECISION_FIELD,
)
from .transcripts.services import SpeakerMappingDecision, record_speaker_mapping_decisions

logger = logging.getLogger(__name__)


SPEAKER_MAPPING_ACTION = "map-speakers"
KNOWN_SPEAKER_APPLY_ACTION = "apply-known-speakers"
KNOWN_SPEAKER_REVIEW_ACTION = "review-known-speakers"
VOICE_REFERENCE_CREATE_ACTION = "create-voice-reference"
GLOSSARY_REFRESH_ACTION = "glossary-refresh"
GLOSSARY_EPISODE_ACTION = "glossary-episode"
GLOSSARY_GROUP_ACTION = "glossary-group"
GLOSSARY_OCCURRENCE_ACTION = "glossary-occurrence"
GLOSSARY_ADD_ACTION = "glossary-add"
GLOSSARY_REJECT_REPLACEMENT_ACTION = "glossary-reject-replacement"
DRAFT_SPEAKER_ASSIGNMENT_PREFIX = "draft:"
KNOWN_SPEAKER_REVIEW_BULK_VALUE = "__bulk__"
KNOWN_SPEAKER_REVIEW_BLANK_VALUE = "__blank__"


class VideoUploadValidationMixin:
    cleaned_data: dict[str, Any]

    def clean_original(self) -> Any:
        original = self.cleaned_data.get("original")
        if isinstance(original, UploadedFile):
            validate_video_upload(original)
        return original

    def save(self, commit: bool = True) -> Video:
        video = super().save(commit=False)  # type: ignore[misc]
        changed = self.changed_data  # type: ignore[attr-defined]
        generated = GENERATED_POSTER_NAME.fullmatch(Path(video.poster.name or "").name)
        if "original" in changed and "poster" not in changed and generated:
            # The new video gets a still of its own. Only the name goes: the save retires the old file.
            video.poster.name = None
        if commit:
            save_video_with_derivations(video)
            self._save_m2m()  # type: ignore[attr-defined]
        return video


class VideoForm(VideoUploadValidationMixin, forms.ModelForm):
    """Simple model form for Video with only the ``original`` file field."""

    class Meta:
        model = Video
        fields = ["original"]


class BaseVideoForm(VideoUploadValidationMixin, BaseCollectionMemberForm):
    """Base form for Video admin views with tag and file widgets, plus collection support."""

    class Meta:
        widgets = {
            "tags": widgets.AdminTagWidget,
            "original": forms.FileInput,
            "poster": forms.ClearableFileInput,
        }

    permission_policy = video_permission_policy


def get_video_form() -> type[forms.ModelForm]:
    """Return a model form class for Video, ensuring the collection field is included."""
    fields = Video.admin_form_fields
    if "collection" not in fields:
        # force addition of the 'collection' field, because leaving it out can
        # cause dubious results when multiple collections exist (e.g. adding the
        # media to the root collection where the user may not have permission) -
        # and when only one collection exists, it will get hidden anyway.
        fields = cast(tuple[str, str, str, str], tuple(list(fields) + ["collection"]))

    return modelform_factory(
        Video,
        form=BaseVideoForm,
        fields=fields,
    )


class ChapterMarkForm(forms.ModelForm):
    """Model form for manually creating or editing a single chapter mark."""

    class Meta:
        model = ChapterMark
        fields = ("start", "title", "link", "image")


class FFProbeStartField(forms.TimeField):
    """Time field for finite elapsed ffprobe offsets representable within one day."""

    def to_python(self, value: Any) -> time | None:
        if value in self.empty_values or isinstance(value, time):
            return super().to_python(value)
        try:
            seconds = float(value)
            if not math.isfinite(seconds) or not 0 <= seconds < 86400:
                raise ValueError("Chapter offset is outside one day")
            microseconds = round(seconds * 1_000_000)
            if microseconds >= 86_400_000_000:
                raise ValueError("Chapter offset rounds outside one day")
            hours, remainder = divmod(microseconds, 3_600_000_000)
            minutes, remainder = divmod(remainder, 60_000_000)
            whole_seconds, fraction = divmod(remainder, 1_000_000)
            return time(hours, minutes, whole_seconds, fraction)
        except (TypeError, ValueError, OverflowError):
            raise ValidationError(
                _("Invalid chaptermark start: %(start)s"),
                code="invalid",
                params={"start": value},
            )


class FFProbeChapterMarkForm(forms.ModelForm):
    """Model form for chapter marks extracted from audio files via ffprobe."""

    start = FFProbeStartField()

    class Meta:
        model = ChapterMark
        fields = ("start", "title")


def parse_chaptermark_line(line: str) -> ChapterMark:
    """Parse a single ``HH:MM:SS Title text`` line into an unsaved ChapterMark."""

    def raise_line_validation_error() -> NoReturn:
        raise ValidationError(
            _("Invalid chaptermark line: %(line)s"),
            code="invalid",
            params={"line": line},
        )

    line_parts = line.split()
    if len(line_parts) < 2:
        raise_line_validation_error()
    start, *parts = line_parts
    title = " ".join(parts)
    form = ChapterMarkForm({"start": start, "title": title})
    if form.is_valid():
        return form.save(commit=False)
    else:
        return raise_line_validation_error()


class ChapterMarksField(forms.CharField):
    """Multi-line text field that parses each line into a ChapterMark instance."""

    def to_python(self, value: str | None) -> list[ChapterMark]:  # type: ignore[override]
        if value is None:
            return []
        if len(value) > 262_144 or sum(bool(line.strip()) for line in value.split("\n")) > 1000:
            raise ValidationError(_("Chapter input exceeds 1000 chapters or 262144 characters"), code="invalid")
        chaptermarks: list[ChapterMark] = []
        starts: set[time] = set()
        for line in value.split("\n"):
            if not line.strip():
                # skip empty lines; browsers end lines with CRLF, so a "\r" is left of them
                continue
            mark = parse_chaptermark_line(line)
            if mark.start in starts:
                raise ValidationError(_("Duplicate chapter start"), code="invalid")
            starts.add(mark.start)
            chaptermarks.append(mark)
        return chaptermarks


class AudioForm(BaseCollectionMemberForm):
    """Form for creating and editing Audio objects in the Wagtail admin.

    Includes a ``chaptermarks`` text area where editors can paste chapter
    marks line by line. On save, chapter marks are synced: manually entered
    marks take priority, otherwise marks are extracted from uploaded audio
    files via ffprobe.
    """

    chaptermarks = ChapterMarksField(
        label=_("Chaptermarks"),
        widget=forms.Textarea,
        required=False,
        help_text=_("One chapter per line, with hours, minutes and seconds: 00:05:30 Title"),
    )
    permission_policy = audio_permission_policy

    class Meta:
        model = Audio
        fields = list(Audio.admin_form_fields) + ["collection"]
        widgets = {
            "tags": widgets.AdminTagWidget,
            "m4a": forms.ClearableFileInput,
            "mp3": forms.ClearableFileInput,
            "oga": forms.ClearableFileInput,
            "opus": forms.ClearableFileInput,
        }

    def __init__(self, *args: Any, using: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.using = using
        self.fields["transcript_diarization_mode"].required = False

    def clean_transcript_diarization_mode(self) -> str:
        return self.cleaned_data.get("transcript_diarization_mode") or Audio.TranscriptDiarizationMode.INHERIT

    def clean_m4a(self) -> Any:
        return self._clean_audio_upload("m4a")

    def clean_mp3(self) -> Any:
        return self._clean_audio_upload("mp3")

    def clean_oga(self) -> Any:
        return self._clean_audio_upload("oga")

    def clean_opus(self) -> Any:
        return self._clean_audio_upload("opus")

    def _clean_audio_upload(self, audio_format: str) -> Any:
        upload = self.cleaned_data.get(audio_format)
        if isinstance(upload, UploadedFile):
            validate_audio_upload(upload, audio_format=audio_format)
        return upload

    def get_chaptermarks_from_field_or_files(self, audio: Audio) -> list[ChapterMark]:
        chaptermarks = list(self.cleaned_data["chaptermarks"])
        if len(chaptermarks) == 0:
            # get chaptermarks from one of the changed files
            changed_audio_formats = []
            for audio_format in audio.audio_formats:
                form_file = self.cleaned_data.get(audio_format)
                if form_file is None:
                    continue
                if form_file != getattr(audio, audio_format):
                    changed_audio_formats.append(audio_format)
            if len(changed_audio_formats) == 0:
                return []
            try:
                chaptermark_data = audio.get_chaptermark_data_from_file(changed_audio_formats[0])
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError, ValueError, KeyError):
                logger.warning("Skipping audio chapter extraction after probe failure", exc_info=True)
                return []
            by_start: dict[time, ChapterMark] = {}
            for data in chaptermark_data:
                form = FFProbeChapterMarkForm(data)
                if not form.is_valid():
                    raise ValidationError(form.errors.as_json(), code="invalid")
                chaptermark = form.save(commit=False)
                if chaptermark.start in by_start:
                    # The earlier chapter has no length, so the later one is the audible one.
                    logger.warning("Skipping an audio file chapter that shares its start time %s", chaptermark.start)
                by_start[chaptermark.start] = chaptermark
            chaptermarks.extend(by_start.values())
        return chaptermarks

    def save_chaptermarks(self, audio: Audio) -> None:
        # Chapter marks should be saved following this logic:
        #  1. If there are manually added chapter marks in the form, just use them
        #  2. If the form has no chapter marks, but an audio file was changed or
        #     added, look for chapter marks in the audio content
        #  3. Sync changed chapter marks back to database
        try:
            chaptermarks = self.get_chaptermarks_from_field_or_files(audio)
        except ValidationError:
            logger.warning("Skipping audio chapter extraction after invalid chapter data", exc_info=True)
            return
        for cm in chaptermarks:
            cm.audio = audio
        ChapterMark.objects.sync_chaptermarks(
            audio,
            chaptermarks,
            update_urls=False,
            using=self.using,
            fit_recording=self.chaptermarks_fit_recording(),
        )

    def chaptermarks_fit_recording(self) -> bool:
        """The page of an audio sends the stored marks with every save. Those from the new file fit."""
        return not self.cleaned_data["chaptermarks"]

    def save(self, commit: bool = True) -> Audio:
        audio = super().save(commit=False)
        if commit:
            if set(self.changed_data).intersection(Audio.audio_formats):
                # The stored duration describes the replaced files, so drop it and let
                # save_audio_with_derivations probe the new ones.
                audio.duration = None
            save_audio_with_derivations(audio, using=self.using)
            self._save_m2m()
            self.save_chaptermarks(audio)
        return audio


class AudioUploadForm(AudioForm):
    """Form for new audio with one file field that recognizes the format, see ``CAST_AUDIO_UPLOAD_SINGLE_FILE``."""

    # What nobody needs for an upload; the templates fold these fields away.
    more_field_names = ("subtitle", "transcript_diarization_mode", "tags", "chaptermarks")

    file = forms.FileField(
        label=_("Audio file"),
        help_text=_("MP3, M4A, OGA or Opus. Every app and browser plays MP3."),
        widget=forms.FileInput(attrs={"accept": "audio/*,.mp3,.m4a,.oga,.ogg,.opus"}),
    )
    field_order = ["title", "file"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for audio_format in Audio.audio_formats:
            del self.fields[audio_format]

    def clean_file(self) -> UploadedFile:
        upload = self.cleaned_data["file"]
        audio_format = audio_format_of_name(upload.name)
        if audio_format is None:
            raise ValidationError(
                _("This is not an audio file for podcasts. Choose an MP3, M4A, OGA or Opus file."),
                code="invalid_extension",
            )
        validate_audio_upload(upload, audio_format=audio_format)
        # The model form saves the file in the field of its format.
        self.cleaned_data[audio_format] = upload
        return upload

    @property
    def main_fields(self) -> list[forms.BoundField]:
        return [field for field in self if field.name not in self.more_field_names]

    @property
    def more_fields(self) -> list[forms.BoundField]:
        return [field for field in self if field.name in self.more_field_names]

    @property
    def more_fields_have_errors(self) -> bool:
        return any(field.errors for field in self.more_fields)


def get_audio_upload_form() -> type[AudioForm]:
    """Return the form class for new audio."""
    return AudioUploadForm if appsettings.CAST_AUDIO_UPLOAD_SINGLE_FILE else AudioForm


class TranscriptAudioChoiceField(forms.ModelChoiceField):
    allowed_audio: Any

    def label_from_instance(self, audio: Audio) -> str:
        titles = [episode.title for episode in audio.episodes.all()]
        return " / ".join(titles) + " — " + str(audio.title or "") if titles else str(audio.title or "")

    def to_python(self, value: Any) -> Any:
        from django.urls import reverse
        from django.utils.html import format_html

        if value and self.queryset is not None:
            existing = Transcript.objects.filter(audio_id=value).first() if str(value).isdigit() else None
            if existing is not None and self.allowed_audio.filter(pk=value).exists():
                raise ValidationError(
                    format_html(
                        'This audio already has a transcript. <a href="{}">Edit the existing transcript</a>.',
                        reverse("cast-transcript:edit", args=(existing.pk,)),
                    )
                )
        return super().to_python(value)


class TranscriptForm(BaseCollectionMemberForm):
    """Form for creating and editing Transcript objects in the Wagtail admin.

    Validates uploaded transcript files: Podlove JSON must contain a
    ``transcripts`` key, DOTe JSON must contain ``lines`` with required
    fields, and WebVTT files must start with the ``WEBVTT`` header. Stored
    files kept on edit are not read again; they were validated on upload.
    """

    permission_policy = transcript_permission_policy

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        user = kwargs.get("user")
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields["audio"].queryset = audio_permission_policy.instances_user_has_permission_for(user, "choose")
        if self.instance.pk is None:
            allowed = self.fields["audio"].queryset
            field = TranscriptAudioChoiceField(
                queryset=allowed.filter(transcript__isnull=True).prefetch_related("episodes"),
                label=self.fields["audio"].label,
            )
            field.allowed_audio = allowed
            self.fields["audio"] = field

    class Meta:
        model = Transcript
        fields = list(Transcript.admin_form_fields) + ["collection"]
        widgets = {
            "podlove": forms.ClearableFileInput,
            "vtt": forms.ClearableFileInput,
            "dote": forms.ClearableFileInput,
        }

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        if not self.errors and not any(cleaned.get(name) for name in ("podlove", "vtt", "dote")):
            raise ValidationError(_("Upload at least one transcript file."))
        return cleaned

    def clean_podlove(self) -> Any:
        podlove = self.cleaned_data.get("podlove")
        if not isinstance(podlove, UploadedFile):
            return podlove  # empty, cleared or the stored file kept: only new uploads are validated
        max_bytes = int(appsettings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES)
        data = self._load_json(podlove, field_label="Podlove", max_bytes=max_bytes)
        if isinstance(data, dict) and "lines" in data:
            raise ValidationError(_("This is a DOTe file. Upload it in the DOTe Transcript field."))
        if not isinstance(data, dict) or "transcripts" not in data:
            raise ValidationError(_("Podlove transcript must include a top-level 'transcripts' key."))
        if not isinstance(data["transcripts"], list):
            raise ValidationError(_("Podlove transcript 'transcripts' must be a list."))
        validate_transcript_extension(podlove, field_name="podlove", label=str(_("Podlove Transcript")))
        return podlove

    def clean_dote(self) -> Any:
        dote = self.cleaned_data.get("dote")
        if not isinstance(dote, UploadedFile):
            return dote  # empty, cleared or the stored file kept: only new uploads are validated
        max_bytes = int(appsettings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES)
        data = self._load_json(dote, field_label="DOTe", max_bytes=max_bytes)
        if isinstance(data, dict) and "transcripts" in data:
            raise ValidationError(_("This is a Podlove file. Upload it in the Podlove Transcript field."))
        if not isinstance(data, dict) or "lines" not in data:
            raise ValidationError(_("DOTe transcript must include a top-level 'lines' key."))
        lines = data["lines"]
        if not isinstance(lines, list):
            raise ValidationError(_("DOTe transcript 'lines' must be a list."))
        required_keys = {"startTime", "endTime", "speakerDesignation", "text"}
        for line in lines:
            if not isinstance(line, dict):
                raise ValidationError(_("DOTe transcript lines must be objects."))
            missing_keys = required_keys.difference(line.keys())
            if missing_keys:
                missing_display = ", ".join(sorted(missing_keys))
                raise ValidationError(
                    _("DOTe transcript lines must include keys: %(keys)s."),
                    params={"keys": missing_display},
                )
            for key in ("startTime", "endTime"):
                if dote_timestamp_to_ms(line[key]) is None:
                    raise ValidationError(
                        _("DOTe transcript %(key)s values must use the HH:MM:SS,mmm format, got %(value)s."),
                        params={"key": key, "value": repr(line[key])[:50]},
                    )
        validate_transcript_extension(dote, field_name="dote", label=str(_("DOTe Transcript")))
        return dote

    def clean_vtt(self) -> Any:
        vtt = self.cleaned_data.get("vtt")
        if not isinstance(vtt, UploadedFile):
            return vtt  # empty, cleared or the stored file kept: only new uploads are validated
        validate_transcript_upload(vtt, max_bytes=int(appsettings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES))
        header = self._read_header(vtt)
        if header.startswith(("{", "[")):
            data = self._load_json(
                vtt,
                field_label="WebVTT",
                max_bytes=int(appsettings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES),
                stored_reader=False,
            )
            destination = (
                _("Podlove Transcript") if isinstance(data, dict) and "transcripts" in data else _("DOTe Transcript")
            )
            raise ValidationError(
                _("This is a JSON file. Upload it in the %(field)s field."), params={"field": destination}
            )
        if not header.startswith("WEBVTT"):
            raise ValidationError(_("WebVTT transcripts must start with the WEBVTT header."))
        validate_transcript_extension(vtt, field_name="vtt", label=str(_("WebVTT Transcript")))
        return vtt

    def save(self, commit: bool = True) -> Transcript:
        from .transcripts.versions import replacing

        transcript = super().save(commit=False)
        changed = any(name in self.changed_data for name in ("podlove", "dote", "vtt"))
        if commit:
            if changed:
                with replacing(transcript):
                    transcript.speakers = ""
                    transcript.corrections = ""
                    save_transcript_with_derivations(transcript)
            else:
                save_transcript_with_derivations(transcript)
            self._save_m2m()
        elif changed:
            transcript.speakers = ""
            transcript.corrections = ""
        return transcript

    @staticmethod
    def _load_json(
        uploaded_file: UploadedFile | IO[bytes], *, field_label: str, max_bytes: int, stored_reader: bool = True
    ) -> Any:
        try:
            validate_transcript_upload(uploaded_file, max_bytes=max_bytes)
            uploaded_file.seek(0)
            content = uploaded_file.read(max_bytes + 1)
            if (content.decode("utf-8-sig") if isinstance(content, bytes) else content).lstrip().startswith("WEBVTT"):
                raise ValidationError(_("This is a WebVTT file. Upload it in the WebVTT Transcript field."))
            if not stored_reader:
                return json.loads(content)  # only identifies the right field for a misplaced JSON upload
            if isinstance(content, str):
                content = content.encode("utf-8")
            if len(content) > parsing.MAX_STORED_TRANSCRIPT_JSON_BYTES:
                raise ValidationError(
                    _("%(field)s transcript exceeds the %(limit)s MiB limit for stored transcript JSON."),
                    params={"field": field_label, "limit": parsing.MAX_STORED_TRANSCRIPT_JSON_BYTES // (1024 * 1024)},
                )
            if content.startswith(codecs.BOM_UTF8):
                raise ValidationError(
                    _("%(field)s transcript must be UTF-8 JSON without a byte order mark."),
                    params={"field": field_label},
                )
            # Parse like the stored-artifact reader, so an accepted upload stays readable after saving.
            return parsing.read_json_artifact(io.BytesIO(content))
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError, RecursionError, parsing.TranscriptArtifactError):
            raise ValidationError(_("%(field)s transcript is not valid JSON."), params={"field": field_label})
        finally:
            try:
                uploaded_file.seek(0)
            except Exception:
                pass

    @staticmethod
    def _read_header(uploaded_file: UploadedFile | IO[str] | IO[bytes], size: int = 32) -> str:
        try:
            uploaded_file.seek(0)
            header = uploaded_file.read(size)
        finally:
            try:
                uploaded_file.seek(0)
            except Exception:
                pass
        if isinstance(header, bytes):
            return header.decode("utf-8-sig", errors="ignore").lstrip()
        return str(header).lstrip()


class SpeakerContributorMappingForm(forms.Form):
    """Dynamic form mapping raw transcript speaker labels to durable targets."""

    action = forms.CharField(initial=SPEAKER_MAPPING_ACTION, widget=forms.HiddenInput())
    speaker_mapping: dict[str, str]
    mapping_updates: dict[str, dict[str, Any]]

    def __init__(
        self,
        *args: Any,
        speaker_mappings: list[TranscriptSpeakerMapping] | None = None,
        speaker_labels: list[str] | None = None,
        contributor_assignments: list[EpisodeContributor],
        multiple_episodes: bool = False,
        source_episode: Any | None = None,
        **kwargs: Any,
    ) -> None:
        del source_episode
        super().__init__(*args, **kwargs)
        self.speaker_mappings = speaker_mappings or []
        self.speaker_labels = speaker_labels or [mapping.speaker_label for mapping in self.speaker_mappings]
        self.contributor_assignments = contributor_assignments
        self.contributor_lookup: dict[str, Contributor] = {}
        self.contributor_value_by_id: dict[int, str] = {}
        choices: list[tuple[str, str]] = [("", str(_("No name yet")))]
        seen_contributor_values = set()
        for assignment in contributor_assignments:
            assignment_value = self._assignment_value(assignment)
            if assignment_value in seen_contributor_values:
                continue
            seen_contributor_values.add(assignment_value)
            self.contributor_lookup[assignment_value] = assignment.contributor
            if assignment.contributor_id is not None:
                self.contributor_value_by_id.setdefault(assignment.contributor_id, assignment_value)
            choices.append((assignment_value, self._assignment_label(assignment, multiple_episodes=multiple_episodes)))
        self.speaker_field_names: dict[str, str] = {}
        self.display_field_names: dict[str, str] = {}
        self.mapping_by_label = {mapping.speaker_label: mapping for mapping in self.speaker_mappings}
        for index, speaker_label in enumerate(self.speaker_labels):
            field_name = f"speaker_{index}"
            display_field_name = f"speaker_display_name_{index}"
            mapping = self.mapping_by_label.get(speaker_label)
            self.speaker_field_names[field_name] = speaker_label
            self.display_field_names[display_field_name] = speaker_label
            target_field = forms.ChoiceField(label=_("Contributor"), choices=choices, required=False)
            display_field = forms.CharField(label=_("Name for this transcript only"), max_length=128, required=False)
            if mapping is not None and mapping.review_state != TranscriptSpeakerMapping.ReviewState.STALE:
                if mapping.contributor_id is not None:
                    target_field.initial = self.contributor_value_by_id.get(mapping.contributor_id, "")
                elif mapping.display_name:
                    display_field.initial = mapping.display_name
            for assignment in contributor_assignments:
                if assignment.display_name == speaker_label:
                    target_field.initial = self._assignment_value(assignment)
                    target_field.disabled = True
                    display_field.initial = ""
                    display_field.disabled = True
                    break
            self.fields[field_name] = target_field
            self.fields[display_field_name] = display_field

    @staticmethod
    def _assignment_value(assignment: EpisodeContributor) -> str:
        if assignment.pk is not None:
            return str(assignment.pk)
        # Draft revision inline children do not have primary keys yet; use the episode/contributor/role tuple
        # that uniquely identifies persisted episode contributor assignments instead of a request-local index.
        return (
            f"{DRAFT_SPEAKER_ASSIGNMENT_PREFIX}{assignment.episode.pk}:{assignment.contributor_id}:{assignment.role}"
        )

    @staticmethod
    def _assignment_label(assignment: EpisodeContributor, *, multiple_episodes: bool) -> str:
        label = f"{assignment.display_name} ({assignment.get_role_display()})"
        if multiple_episodes:
            label = f"{label} — {assignment.episode.title}"
        return label

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        speaker_mapping = {}
        mapping_updates: dict[str, dict[str, Any]] = {}
        raw_speaker_labels = {parsing.clean_speaker_label(label) for label in self.speaker_labels}
        display_field_by_label = {
            speaker_label: field_name for field_name, speaker_label in self.display_field_names.items()
        }
        for field_name, speaker_label in self.speaker_field_names.items():
            contributor_value = cleaned_data.get(field_name)
            display_name = parsing.clean_speaker_label(cleaned_data.get(display_field_by_label[speaker_label]))
            contributor = self.contributor_lookup.get(contributor_value) if contributor_value else None
            if contributor_value and contributor is None:
                self.add_error(field_name, _("Select a valid contributor."))
                continue
            if contributor is not None and display_name:
                self.add_error(display_field_by_label[speaker_label], _("Use either a contributor or a display name."))
                continue
            if display_name and display_name in raw_speaker_labels:
                self.add_error(
                    display_field_by_label[speaker_label],
                    _("Use a display name that does not match a raw transcript speaker label."),
                )
                continue
            if contributor is not None:
                speaker_mapping[speaker_label] = contributor.display_name
            elif display_name:
                speaker_mapping[speaker_label] = display_name
            mapping_updates[speaker_label] = {
                "mapping": self.mapping_by_label.get(speaker_label),
                "contributor": contributor,
                "display_name": display_name,
            }
        self.speaker_mapping = speaker_mapping
        self.mapping_updates = mapping_updates
        return cleaned_data

    def save(self) -> int:
        """Store the submitted decisions and return how many rows changed."""
        return record_speaker_mapping_decisions(
            SpeakerMappingDecision(update["mapping"], update["contributor"], update["display_name"])
            for update in self.mapping_updates.values()
            if update["mapping"] is not None
        )


class KnownSpeakerSegmentReviewForm(forms.Form):
    """Dynamic form for per-segment known-speaker editor decisions."""

    action = forms.CharField(initial=KNOWN_SPEAKER_REVIEW_ACTION, widget=forms.HiddenInput())
    segment_decisions: dict[int, dict[str, str] | None]

    def __init__(
        self,
        *args: Any,
        segments: list[dict[str, Any]],
        contributor_assignments: list[EpisodeContributor],
        multiple_episodes: bool = False,
        segment_positions: list[int] | None = None,
        **kwargs: Any,
    ) -> None:
        del multiple_episodes
        super().__init__(*args, **kwargs)
        self.segments = segments
        self.segment_field_names: dict[str, int] = {}
        self.speaker_choice_lookup: dict[str, str] = {}
        self.speaker_value_by_name: dict[str, str] = {}
        positions = list(range(len(segments))) if segment_positions is None else segment_positions
        speaker_names = self._speaker_names([segments[position] for position in positions], contributor_assignments)
        choices: list[tuple[str, str]] = [
            (KNOWN_SPEAKER_REVIEW_BULK_VALUE, str(_("As suggested"))),
            (KNOWN_SPEAKER_REVIEW_BLANK_VALUE, str(_("No name"))),
        ]
        for name in speaker_names:
            value = self._speaker_choice_value(name)
            self.speaker_choice_lookup[value] = name
            self.speaker_value_by_name[name] = value
            choices.append((value, name))
        for position in positions:
            segment = segments[position]
            field_name = f"known_speaker_segment_{position}"
            self.segment_field_names[field_name] = position
            time_label = parsing.format_sample_timestamp(parsing.parse_timestamp_seconds(segment.get("start")))
            field = forms.ChoiceField(
                label=_("Resolution"),
                choices=choices,
                required=False,
                # The table shows no label; the time tells the 50 fields of a page apart.
                widget=forms.Select(attrs={"aria-label": f"{_('Resolution')} {time_label}".strip()}),
            )
            field.initial = self._initial_value(segment)
            self.fields[field_name] = field

    @classmethod
    def _speaker_names(
        cls,
        segments: list[dict[str, Any]],
        contributor_assignments: list[EpisodeContributor],
    ) -> list[str]:
        names: list[str] = []
        for segment in segments:
            cls._append_name(names, segment.get("speaker"))
            cls._append_candidate_names(names, segment.get("candidates"))
            decision = known_speakers.normalize_editor_decision(segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD))
            if decision is not None:
                cls._append_name(names, decision["speaker"])
        for assignment in contributor_assignments:
            cls._append_name(names, assignment.display_name)
        return names

    @classmethod
    def _append_candidate_names(cls, names: list[str], candidates: object) -> None:
        if not isinstance(candidates, list):
            return
        for candidate in candidates:
            if isinstance(candidate, dict):
                cls._append_name(
                    names,
                    candidate.get("speaker") or candidate.get("name") or candidate.get("display_name"),
                )
            else:
                cls._append_name(names, candidate)

    @staticmethod
    def _append_name(names: list[str], value: object) -> None:
        name = parsing.clean_speaker_label(value)
        if name and name not in names:
            names.append(name)

    @staticmethod
    def _speaker_choice_value(name: str) -> str:
        return f"speaker:{name}"

    def _initial_value(self, segment: dict[str, Any]) -> str:
        decision = known_speakers.normalize_editor_decision(segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD))
        if decision is None:
            return KNOWN_SPEAKER_REVIEW_BULK_VALUE
        if decision["action"] == KNOWN_SPEAKER_DECISION_REJECT:
            return KNOWN_SPEAKER_REVIEW_BLANK_VALUE
        return self.speaker_value_by_name[decision["speaker"]]

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        segment_decisions: dict[int, dict[str, str] | None] = {}
        for field_name, position in self.segment_field_names.items():
            if field_name not in self.data:
                continue
            value = cleaned_data.get(field_name) or KNOWN_SPEAKER_REVIEW_BULK_VALUE
            if value == KNOWN_SPEAKER_REVIEW_BULK_VALUE:
                segment_decisions[position] = None
            elif value == KNOWN_SPEAKER_REVIEW_BLANK_VALUE:
                segment_decisions[position] = {"action": KNOWN_SPEAKER_DECISION_REJECT, "speaker": ""}
            else:
                speaker = self.speaker_choice_lookup[value]
                suggested_speaker = parsing.clean_speaker_label(self.segments[position].get("speaker"))
                action = (
                    KNOWN_SPEAKER_DECISION_APPROVE if speaker == suggested_speaker else KNOWN_SPEAKER_DECISION_CORRECT
                )
                segment_decisions[position] = {"action": action, "speaker": speaker}
        self.segment_decisions = segment_decisions
        return cleaned_data


class VoiceReferenceCandidateCreateForm(forms.Form):
    """Validate a transcript voice-reference candidate create action."""

    action = forms.CharField(initial=VOICE_REFERENCE_CREATE_ACTION, widget=forms.HiddenInput())
    speaker_label = forms.CharField(widget=forms.HiddenInput())
    candidate_rank = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    candidate_token = forms.CharField(widget=forms.HiddenInput())
    voice_reference_status = forms.ChoiceField(
        choices=(
            (ContributorVoiceReference.Status.PENDING, _("Save pending reference")),
            (ContributorVoiceReference.Status.APPROVED, _("Create approved reference")),
        )
    )
    consent_confirmed = forms.BooleanField(required=False)

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        status = cleaned_data.get("voice_reference_status")
        consent_confirmed = bool(cleaned_data.get("consent_confirmed"))
        if status == ContributorVoiceReference.Status.APPROVED and not consent_confirmed:
            raise ValidationError(_("Creating an approved voice reference requires confirmed contributor consent."))
        return cleaned_data


GLOSSARY_DECISION_CHOICES = ((STATE_APPROVED, _("Approve")), (STATE_REJECTED, _("Reject")))


class GlossaryEpisodeForm(forms.Form):
    """Choose the episode whose contributors and podcast form a transcript's glossary."""

    episode = forms.ModelChoiceField(queryset=Episode.objects.none(), label=_("Episode"))

    def __init__(self, *args: Any, transcript: Transcript, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        field = cast(forms.ModelChoiceField, self.fields["episode"])
        field.queryset = Episode.objects.filter(podcast_audio_id=transcript.audio_id).order_by("pk")


class GlossaryGroupDecisionForm(forms.Form):
    """Approve or reject every proposal for one replacement."""

    to = forms.CharField()
    decision = forms.ChoiceField(choices=GLOSSARY_DECISION_CHOICES)


class GlossaryAddForm(forms.Form):
    """Approve one original of a proposal group and add it to the glossary."""

    original = forms.CharField()
    to = forms.CharField()


class GlossarySpanForm(forms.Form):
    """Position of one replacement in the raw text of a segment."""

    start_ms = forms.IntegerField(min_value=0)
    start = forms.IntegerField(min_value=0)
    end = forms.IntegerField(min_value=0)


class GlossaryReplacementRejectForm(GlossarySpanForm):
    """Reject one replacement in effect, identified by position and target."""

    to = forms.CharField()


class GlossaryOccurrenceDecisionForm(GlossarySpanForm):
    """Approve or reject one proposal occurrence."""

    to = forms.CharField()
    decision = forms.ChoiceField(choices=GLOSSARY_DECISION_CHOICES)


class NonEmptySearchForm(SearchForm):
    """
    A simple search form that takes a single search term.

    It raises an ValidationError if the search term is empty
    or only consists of spaces. Needed after SearchForm changed
    behaviour in Wagtail 4.2.
    """

    def clean_q(self) -> str:
        """
        Make sure the search term is not empty.
        """
        query = self.cleaned_data["q"].strip()
        if not query:
            raise forms.ValidationError(_("Please enter a search term"))
        return query


class SelectThemeForm(forms.Form):
    """Form for selecting the active template theme via the theme switcher view."""

    template_base_dir = forms.ChoiceField(
        choices=[],
        label=_("Theme"),
        help_text=_("Select a theme for this site."),
        required=True,
    )
    next = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["template_base_dir"].choices = get_template_base_dir_choices()  # type: ignore


# The collection permissions in Wagtail's group form, like those of images and documents.
# The permission policies only read these; the same permission on the group itself has no effect.
# The columns of the form follow the order of the codenames, so the labels have to as well.
GroupAudioPermissionFormSet = collection_member_permission_formset_factory(
    Audio,
    [
        ("add_audio", _("Add"), _("Add/edit audio files you own")),
        ("change_audio", _("Edit"), _("Edit any audio file")),
        ("choose_audio", _("Choose"), _("Select audio files in choosers")),
    ],
    "cast/audio/permissions_formset.html",
)

GroupVideoPermissionFormSet = collection_member_permission_formset_factory(
    Video,
    [
        ("add_video", _("Add"), _("Add/edit videos you own")),
        ("change_video", _("Edit"), _("Edit any video")),
        ("choose_video", _("Choose"), _("Select videos in choosers")),
    ],
    "cast/video/permissions_formset.html",
)

# Transcripts have no owner: adding does not include editing, and deleting is a permission of its own.
GroupTranscriptPermissionFormSet = collection_member_permission_formset_factory(
    Transcript,
    [
        ("add_transcript", _("Add"), _("Add transcripts")),
        ("change_transcript", _("Edit"), _("Edit any transcript")),
        ("choose_transcript", _("Choose"), _("Select transcripts in choosers")),
        ("delete_transcript", _("Delete"), _("Delete any transcript")),
    ],
    "cast/transcript/permissions_formset.html",
)
