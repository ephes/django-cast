import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.utils.translation import gettext_lazy as _
from wagtail.models import CollectionMember
from wagtail.search import index

from cast.file_replacement import StagedFileReplacementGroup
from cast.media_derivation import TRANSCRIPT_SPEAKER_MAPPING_ARTIFACT_FIELDS

from ..private_storage import get_transcript_storage
from ..transcripts import dote, known_speakers, parsing, podlove, services, speaker_samples, voice_references
from ..transcripts.dote import (
    convert_dote_to_podcastindex_transcript,
    convert_segments as convert_segments,
    time_to_seconds as time_to_seconds,
)
from ..transcripts.known_speakers import (
    KNOWN_SPEAKER_DECISION_APPROVE as KNOWN_SPEAKER_DECISION_APPROVE,
    KNOWN_SPEAKER_DECISION_CORRECT as KNOWN_SPEAKER_DECISION_CORRECT,
    KNOWN_SPEAKER_DECISION_REJECT as KNOWN_SPEAKER_DECISION_REJECT,
    KNOWN_SPEAKER_EDITOR_DECISION_FIELD,
)
from ..transcripts.speaker_samples import TranscriptSpeakerSample
from ..transcripts.voice_references import TranscriptVoiceReferenceCandidate
from . import Audio
from .contributors import Contributor, get_voice_reference_storage


class Transcript(CollectionMember, index.Indexed, models.Model):
    """A transcript associated with an Audio instance.

    Supports three formats: Podlove (JSON for the web player), WebVTT
    (for feeds and podcast clients), and DOTe (JSON for feeds).
    """

    audio = models.OneToOneField(Audio, on_delete=models.CASCADE, related_name="transcript")
    podlove = models.FileField(
        upload_to="cast_transcript/",
        storage=get_transcript_storage,
        null=True,
        blank=True,
        verbose_name=_("Podlove Transcript"),
        help_text=_("JSON for the web player. Upload Podlove JSON here, not DOTe or WebVTT."),
    )
    vtt = models.FileField(
        upload_to="cast_transcript/",
        storage=get_transcript_storage,
        null=True,
        blank=True,
        verbose_name=_("WebVTT Transcript"),
        help_text=_("WebVTT for podcast apps. Starts with WEBVTT."),
    )
    dote = models.FileField(
        upload_to="cast_transcript/",
        storage=get_transcript_storage,
        null=True,
        blank=True,
        verbose_name=_("DOTe Transcript"),
        help_text=_("DOTe JSON for podcast apps and the plain-text transcript. Contains lines with timestamps."),
    )
    speakers = models.FileField(
        upload_to="cast_transcript_speakers/",
        storage=get_voice_reference_storage,
        null=True,
        blank=True,
        verbose_name="Known-speaker suggestions",
        help_text=(
            "Private known-speaker suggestions returned by Voxhelm: per-segment "
            "candidates, confidence, margin, uncertainty, and raw diarization "
            "labels. Reviewable editorial state, never public transcript output."
        ),
    )
    corrections = models.FileField(
        upload_to="cast_transcript_corrections/",
        storage=get_voice_reference_storage,
        null=True,
        blank=True,
        verbose_name="Glossary corrections",
        help_text=(
            "Private transcript glossary state: the raw segment text as received, automatic "
            "replacements, proposals and editor decisions. Never public transcript output."
        ),
    )

    previous_version = models.FileField(
        upload_to="cast_transcript_versions/",
        storage=get_voice_reference_storage,
        null=True,
        blank=True,
        editable=False,
        help_text="Private previous files, editorial decisions and speaker mappings, for restoration.",
    )

    source_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        help_text=(
            "Hash of the public Podlove, DOTe and WebVTT artifacts as received from "
            "Voxhelm or uploaded. Approved speaker mappings stay current while it is "
            "unchanged; speaker application does not change it."
        ),
    )
    # When the audio got another recording than the one these files were made from. Empty while they fit.
    outdated_since = models.DateTimeField(null=True, blank=True, editable=False)

    admin_form_fields: tuple[str, ...] = ("audio", "podlove", "vtt", "dote")

    class Meta:
        ordering = ("-id",)
        permissions = (("choose_transcript", "Can choose transcript"),)

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the transcript and record newly received public artifacts.

        A save that replaces, adds or clears a Podlove, DOTe or WebVTT file
        (its stored name differs from the database row, or the row is new)
        counts as receiving new artifacts: ``source_fingerprint`` is set to the
        hash of the files the database row references after the save, in the
        same transaction (see ``mark_artifacts_received``).
        This happens here rather than at each import or upload entry point
        because every way of storing new artifacts (Voxhelm import, admin
        upload, development fixtures, direct ``FieldFile.save`` calls by
        sites) ends in this save; a missed entry point would keep approved
        speaker mappings current for artifacts nobody reviewed them against.

        Writes that derive the public files from the received ones, such as
        applying known-speaker suggestions or rewriting speaker labels, pass
        ``preserve_source_fingerprint=True`` so approved mappings stay
        current. Saves that do not change file names (metadata only) never
        touch the fingerprint.

        New files also count as made from the current recording. They clear
        ``outdated_since`` if no file from before is left: a site shows and
        offers each format, so one old file is enough for wrong words.
        """
        sync_speaker_mappings = kwargs.pop("sync_speaker_mappings", False)
        preserve_source_fingerprint = kwargs.pop("preserve_source_fingerprint", False)
        if sync_speaker_mappings:
            from cast.media_derivation import save_transcript_with_derivations

            save_transcript_with_derivations(
                self, *args, preserve_source_fingerprint=preserve_source_fingerprint, **kwargs
            )
            return
        from cast.media_derivation import _normalize_positional_model_save_arguments, writes_transcript_artifacts

        if args:
            kwargs = _normalize_positional_model_save_arguments(args, kwargs)
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = tuple(kwargs["update_fields"])
        if preserve_source_fingerprint or not writes_transcript_artifacts(kwargs.get("update_fields")):
            super().save(**kwargs)
            return
        # Resolve the alias the way Model.save does, so tracking reads and writes the saved row.
        alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        kwargs["using"] = alias
        with transaction.atomic(using=alias):
            stored_names = self._stored_artifact_names(alias)
            super().save(**kwargs)
            stored = type(self)._default_manager.using(alias).get(pk=self.pk)
            if stored._artifact_names() != stored_names:
                stored.mark_artifacts_received()
                self.source_fingerprint = stored.source_fingerprint
                values: dict[str, Any] = {"source_fingerprint": self.source_fingerprint}
                names = set(stored._artifact_names()) - {""}
                if names and names.isdisjoint(stored_names or ()):
                    self.outdated_since = values["outdated_since"] = None
                type(self)._default_manager.using(alias).filter(pk=self.pk).update(**values)

    def _artifact_names(self) -> tuple[str, ...]:
        return tuple(getattr(self, field_name).name or "" for field_name in TRANSCRIPT_SPEAKER_MAPPING_ARTIFACT_FIELDS)

    def _stored_artifact_names(self, using: str) -> tuple[str, ...] | None:
        """Artifact file names of the database row, or ``None`` for a new row."""
        if self._state.adding or self.pk is None:
            return None
        row = (
            type(self)
            ._default_manager.using(using)
            .filter(pk=self.pk)
            .values_list(*TRANSCRIPT_SPEAKER_MAPPING_ARTIFACT_FIELDS)
            .first()
        )
        if row is None:
            return None
        return tuple(name or "" for name in row)

    def mark_artifacts_received(self) -> None:
        """Record the stored public artifacts as the newly received source.

        Sets ``source_fingerprint`` in memory to the hash of the Podlove, DOTe
        and WebVTT files as they are stored now. ``save()`` calls this when it
        stores new artifact files; call it before saving only when artifact
        bytes were replaced in place under an unchanged file name.
        """
        self.source_fingerprint = self.transcript_artifact_fingerprint()

    def mapping_fingerprint(self) -> str:
        """Fingerprint speaker mappings are reviewed against.

        This is ``source_fingerprint``; rows without one (stored by code that
        bypassed ``save()``) fall back to the hash of the current files.
        """
        return self.source_fingerprint or self.transcript_artifact_fingerprint()

    @staticmethod
    def _should_sync_speaker_mappings(update_fields: Any) -> bool:
        from cast.media_derivation import should_sync_transcript_speaker_mappings

        return should_sync_transcript_speaker_mappings(update_fields)

    def get_all_paths(self) -> set[str]:
        paths = set()
        for field_name in ("podlove", "vtt", "dote"):
            field = getattr(self, field_name)
            if field:
                paths.add(field.name)
        return paths

    @property
    def podlove_data(self) -> dict:
        data = {}
        if self.podlove:
            try:
                with self.podlove.storage.open(self.podlove.name or "", "rb") as file:
                    data = parsing.read_json_artifact(file)
            except (FileNotFoundError, OSError, UnicodeDecodeError, RecursionError, parsing.TranscriptArtifactError):
                data = {}
        return data

    @property
    def dote_data(self) -> dict:
        data = {}
        if self.dote:
            try:
                with self.dote.storage.open(self.dote.name or "", "rb") as file:
                    data = parsing.read_json_artifact(file)
            except (FileNotFoundError, OSError, UnicodeDecodeError, RecursionError, parsing.TranscriptArtifactError):
                data = {}
        return data

    @property
    def speakers_data(self) -> dict:
        """Parsed known-speaker suggestion sidecar, or an empty dict.

        This is private editorial review state. It must never be serialized into
        public transcript output, feeds, theme context, or APIs.
        """
        data: dict = {}
        if self.speakers:
            try:
                with self.speakers.storage.open(self.speakers.name or "", "rb") as file:
                    data = parsing.read_json_artifact(file)
            except (FileNotFoundError, OSError, ValueError, RecursionError, parsing.TranscriptArtifactError):
                data = {}
        return data if isinstance(data, dict) else {}

    @property
    def corrections_data(self) -> dict:
        """Parsed glossary corrections sidecar, or an empty dict.

        Private editorial state like ``speakers_data``: it must never be
        serialized into public transcript output, feeds, theme context, or APIs.
        """
        data: dict = {}
        if self.corrections:
            try:
                with self.corrections.storage.open(self.corrections.name or "", "rb") as file:
                    data = parsing.read_json_artifact(file)
            except (FileNotFoundError, OSError, ValueError, RecursionError, parsing.TranscriptArtifactError):
                data = {}
        return data if isinstance(data, dict) else {}

    def transcript_artifact_fingerprint(self, *, enforce_byte_budget: bool = False) -> str:
        """Return a stable hash for the current raw public transcript artifacts.

        With ``enforce_byte_budget`` (editorial evidence signing), reading stops
        after 10 MiB per artifact or 30 MiB in total and raises
        ``TranscriptArtifactError`` instead of hashing a partial artifact. Storage
        paths (``save()``, public rendering) hash the complete files, so sites
        with a larger upload limit keep working.
        """
        artifact_limit = parsing.MAX_TRANSCRIPT_FINGERPRINT_ARTIFACT_BYTES if enforce_byte_budget else None
        total_limit = parsing.MAX_TRANSCRIPT_FINGERPRINT_TOTAL_BYTES if enforce_byte_budget else None
        digest = hashlib.sha256()
        saw_content = False
        total_bytes = 0
        for field_name in TRANSCRIPT_SPEAKER_MAPPING_ARTIFACT_FIELDS:
            file_field = getattr(self, field_name)
            if not file_field or not file_field.name:
                continue
            artifact_digest = digest.copy()
            try:
                with file_field.storage.open(file_field.name, "rb") as file:
                    artifact_digest.update(field_name.encode("utf-8"))
                    artifact_digest.update(b"\0")
                    artifact_bytes = 0
                    while chunk := file.read(
                        65536
                        if artifact_limit is None or total_limit is None
                        else min(65536, artifact_limit + 1 - artifact_bytes, total_limit + 1 - total_bytes)
                    ):
                        artifact_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if (
                            artifact_limit is not None
                            and total_limit is not None
                            and (artifact_bytes > artifact_limit or total_bytes > total_limit)
                        ):
                            raise parsing.TranscriptArtifactError(
                                "Transcript fingerprint byte budget exceeded (10 MiB per artifact, 30 MiB total). "
                                "Replace the artifact and reload."
                            )
                        artifact_digest.update(chunk)
            except (FileNotFoundError, OSError, ValueError, RecursionError):
                continue
            saw_content = True
            artifact_digest.update(b"\0")
            digest = artifact_digest
        return digest.hexdigest() if saw_content else ""

    def _read_file_bytes(self, field_name: str) -> bytes | None:
        file_field = getattr(self, field_name)
        if not file_field or not file_field.name:
            return None
        try:
            with file_field.storage.open(file_field.name, "rb") as file:
                return file.read()
        except (FileNotFoundError, OSError, ValueError, RecursionError):
            return None

    def sync_speaker_mappings(self, *, using: str | None = None) -> None:
        """Synchronize mappings, raising TranscriptArtifactError on an invalid JSON envelope."""
        services.sync_speaker_mappings(self, using=using)

    def get_speaker_suggestions(self) -> list[dict]:
        """Per-segment known-speaker suggestions for editor review."""
        data = self.speakers_data
        try:
            known_speakers.validate_sidecar(data)
        except parsing.TranscriptArtifactError:
            # Read-only API summaries retain the corrupt-sidecar fallback.
            # Editorial mutations use strict preflight and refuse the artifact.
            return []
        segments = data.get("segments", [])
        return [segment for segment in segments if isinstance(segment, dict)]

    def get_speaker_suggestion_summary(self) -> dict:
        summary = self.speakers_data.get("summary", {})
        return summary if isinstance(summary, dict) else {}

    def has_uncertain_speaker_suggestions(self) -> bool:
        return any(segment.get("speaker_uncertain") for segment in self.get_speaker_suggestions())

    def known_speaker_review_summary(self) -> dict:
        """Reviewable overview of known-speaker suggestions for the admin.

        Surfaces confident/uncertain counts and the confident speaker
        distribution so editors can see uncertainty before approving.
        """
        suggestions = self.get_speaker_suggestions()
        by_speaker: dict[str, int] = {}
        uncertain = 0
        for segment in suggestions:
            if segment.get("speaker_uncertain"):
                uncertain += 1
                continue
            name = segment.get("speaker")
            if name:
                by_speaker[name] = by_speaker.get(name, 0) + 1
        return {
            "total": len(suggestions),
            "confident": len(suggestions) - uncertain,
            "uncertain": uncertain,
            "by_speaker": dict(sorted(by_speaker.items())),
            "metadata": self.get_speaker_suggestion_summary(),
        }

    def apply_known_speaker_suggestions(self, *, smooth: bool = True) -> int:
        """Apply known-speaker suggestions to public transcript output.

        Editor approval step: confident (non-uncertain) per-segment suggestions
        are written into the public Podlove ``speaker``/``voice``, DOTe
        ``speakerDesignation``, and WebVTT voice-label fields, matched to
        segments or cues by start time.

        With ``smooth=True`` (the default), uncertain segments are filled with
        the surrounding confident speaker (carry the previous confident speaker
        forward, backfill any leading gap) so the public transcript reads
        continuously instead of showing speaker-less paragraphs between labeled
        ones. With ``smooth=False`` only confident segments are labeled and
        uncertain ones are left blank for review.

        Either way, a guest without a voice reference is named first: when the
        episode has exactly one contributor references were not sent for and
        exactly one diarization label belongs to no known speaker, or one such
        label holds at least 80 % of the speech on all of them, the uncertain
        segments on that label get the contributor's name. Segments
        flagged as mixed speakers are not named by that rule; with
        ``smooth=True`` the usual smoothing still fills them like any other
        remaining gap.

        Explicit per-segment editor decisions stored in the private sidecar
        take precedence over the confident/smoothed result. Rejected segments
        clear any existing public speaker label for that start time. So do
        segments whose decision was withdrawn, unless a name resolves for them
        without it.

        The raw Voxhelm metadata in the private ``speakers`` sidecar is
        preserved, so the raw per-segment candidates and uncertainty flags stay
        available for audit and re-application. Returns the number of public
        transcript entries matched across stored formats.
        """
        return services.apply_known_speaker_suggestions(self, smooth=smooth)

    def save_known_speaker_editor_decisions(
        self,
        decisions_by_position: Mapping[int, Mapping[str, str] | None],
    ) -> int:
        """Persist per-segment editor decisions in the private sidecar.

        Decisions are additive metadata on each segment. Raw Voxhelm fields
        such as ``speaker``, ``speaker_uncertain``, candidate lists, confidence,
        margin, and raw diarization labels are never overwritten. A withdrawn
        decision leaves a marker, so that applying clears the name it published.
        """
        return services.save_known_speaker_editor_decisions(self, decisions_by_position)

    def get_known_speaker_editor_decisions(self) -> dict[int, dict[str, str]]:
        """Return valid per-segment editor decisions keyed by sidecar position."""
        decisions: dict[int, dict[str, str]] = {}
        for position, segment in enumerate(self.get_speaker_suggestions()):
            decision = known_speakers.normalize_editor_decision(segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD))
            if decision is not None:
                decisions[position] = decision
        return decisions

    def _write_speakers_data(
        self, data: dict[str, Any], *, replacements: StagedFileReplacementGroup | None = None
    ) -> None:
        content = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self._save_file_content("speakers", content, replacements=replacements)

    def _write_corrections_data(
        self, data: dict[str, Any], *, replacements: StagedFileReplacementGroup | None = None
    ) -> None:
        content = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        filename = None if self.corrections else f"audio-{self.audio_id}.corrections.json"
        self._save_file_content("corrections", content, filename=filename, replacements=replacements)

    def _apply_suggestions_to_podlove(
        self, names_by_start_ms: dict[int, str], *, replacements: StagedFileReplacementGroup | None = None
    ) -> int:
        data = self._load_transcript_json("podlove")
        matched, changed = podlove.apply_suggestions(data, names_by_start_ms)
        if changed:
            self._write_transcript_json("podlove", data, replacements=replacements)
        return matched

    def _apply_suggestions_to_dote(
        self, names_by_start_ms: dict[int, str], *, replacements: StagedFileReplacementGroup | None = None
    ) -> int:
        data = self._load_transcript_json("dote")
        matched, changed = dote.apply_suggestions(data, names_by_start_ms)
        if changed:
            self._write_transcript_json("dote", data, replacements=replacements)
        return matched

    def _clear_suggestions_from_podlove(
        self, start_milliseconds: set[int], *, replacements: StagedFileReplacementGroup | None = None
    ) -> int:
        data = self._load_transcript_json("podlove")
        applied, changed = podlove.clear_suggestions(data, start_milliseconds)
        if changed:
            self._write_transcript_json("podlove", data, replacements=replacements)
        return applied

    def _clear_suggestions_from_dote(
        self, start_milliseconds: set[int], *, replacements: StagedFileReplacementGroup | None = None
    ) -> int:
        data = self._load_transcript_json("dote")
        applied, changed = dote.clear_suggestions(data, start_milliseconds)
        if changed:
            self._write_transcript_json("dote", data, replacements=replacements)
        return applied

    def _write_transcript_json(
        self, field_name: str, data: dict, *, replacements: StagedFileReplacementGroup | None = None
    ) -> None:
        # Only called after _load_transcript_json read this field's file, so the
        # field always has a stored name here.
        field = getattr(self, field_name)
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        filename = field.name.rsplit("/", 1)[-1]
        self._save_file_content(field_name, payload, filename=filename, replacements=replacements)

    @property
    def podcastindex_data(self) -> dict:
        data = self.dote_data
        if not data:
            return data
        return convert_dote_to_podcastindex_transcript(data)

    @property
    def previous_version_date(self) -> datetime | None:
        """When the private previous version was kept, or ``None`` when it is unreadable."""
        from ..transcripts.versions import read_previous

        try:
            return datetime.fromisoformat(read_previous(self)["saved_at"])
        except (ValidationError, ValueError):
            return None

    @property
    def plain_text(self) -> str:
        """Passage text for the search index; unreadable or ambiguous files index as empty."""
        from ..transcripts.passages import get_passages

        try:
            return "\n".join(row["text"] for row in get_passages(self))
        except (ValidationError, parsing.TranscriptArtifactError, OSError):
            return ""

    search_fields = [index.SearchField("plain_text")]

    def correct_passage_text(self, start_ms: int, text: str) -> str:
        from ..transcripts.passages import correct_text

        return correct_text(self, start_ms, text)

    def change_passage_speaker(self, start_ms: int, speaker: str) -> None:
        from ..transcripts.passages import change_speaker

        change_speaker(self, start_ms, speaker)

    def get_speaker_labels(self) -> list[str]:
        """Return unique speaker labels used by the Podlove and DOTe transcript files."""
        return services.get_speaker_labels(self)

    def get_speaker_samples(
        self,
        *,
        limit: int = speaker_samples.SPEAKER_SAMPLE_LIMIT,
        max_chars: int = speaker_samples.SPEAKER_SAMPLE_MAX_CHARS,
        min_chars: int = speaker_samples.SPEAKER_SAMPLE_MIN_CHARS,
        min_words: int = speaker_samples.SPEAKER_SAMPLE_MIN_WORDS,
    ) -> dict[str, list[TranscriptSpeakerSample]]:
        """Return short transcript excerpts keyed by diarization speaker label.

        Samples prefer Podlove transcript segments, use DOTe lines as a fallback,
        skip low-information backchannels where possible, and spread the chosen
        examples across each speaker's appearances.
        """
        return services.get_speaker_samples(
            self,
            limit=limit,
            max_chars=max_chars,
            min_chars=min_chars,
            min_words=min_words,
        )

    def get_voice_reference_candidates(
        self,
        *,
        target_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_TARGET_SECONDS,
        min_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_MIN_SECONDS,
        max_gap_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_MAX_GAP_SECONDS,
        limit_per_speaker: int = voice_references.VOICE_REFERENCE_CANDIDATE_LIMIT,
    ) -> list[TranscriptVoiceReferenceCandidate]:
        """Return source-range candidates derived from diarized Podlove segments.

        Candidates are contiguous, same-label Podlove runs with usable start and
        end times. Derivation is read-only: transcript files and private
        known-speaker sidecars are never mutated by this helper.
        """
        return services.get_voice_reference_candidates(
            self,
            target_seconds=target_seconds,
            min_seconds=min_seconds,
            max_gap_seconds=max_gap_seconds,
            limit_per_speaker=limit_per_speaker,
        )

    def rewrite_speaker_labels(self, mapping: Mapping[str, str]) -> bool:
        """Rewrite speaker labels in stored transcript artifacts.

        The mapping is destructive: matching Podlove ``speaker``/``voice``,
        DOTe ``speakerDesignation``, and WebVTT voice-label values are replaced
        in-place. A renamed WebVTT ``Speaker N:`` cue prefix becomes a
        closed ``<v Name>Name: ...</v>`` voice span; renaming it again
        replaces the repeated ``Name:`` as well.
        """
        return services.rewrite_speaker_labels(self, mapping)

    def _load_transcript_json(self, field_name: str, *, strict: bool = False) -> dict[str, Any]:
        file_field = getattr(self, field_name)
        if not file_field:
            return {}
        try:
            with file_field.storage.open(file_field.name, "rb") as file:
                data = parsing.read_json_artifact(file)
        except FileNotFoundError:
            # A missing stored file counts as an absent artifact.
            return {}
        except (
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            RecursionError,
            parsing.TranscriptArtifactError,
        ) as exc:
            if strict:
                raise parsing.TranscriptArtifactError(f"Could not read {field_name} transcript JSON.") from exc
            return {}
        if not isinstance(data, dict):
            if strict:
                raise parsing.TranscriptArtifactError(f"Expected an object in {field_name} transcript JSON.")
            return {}
        return data

    def _save_json_file(
        self, field_name: str, data: dict[str, Any], *, replacements: StagedFileReplacementGroup | None = None
    ) -> None:
        content = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self._save_file_content(field_name, content, replacements=replacements)

    def _load_text_file(self, field_name: str) -> str:
        file_field = getattr(self, field_name)
        try:
            with file_field.open("rb") as file:
                return file.read().decode("utf-8")
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return ""

    def _save_text_file(
        self, field_name: str, content: str, *, replacements: StagedFileReplacementGroup | None = None
    ) -> None:
        self._save_file_content(field_name, content.encode("utf-8"), replacements=replacements)

    def _save_file_content(
        self,
        field_name: str,
        content: bytes,
        *,
        filename: str | None = None,
        replacements: StagedFileReplacementGroup | None = None,
    ) -> None:
        file_field = getattr(self, field_name)
        file_name = filename or file_field.name.rsplit("/", 1)[-1]
        active_replacements = replacements or StagedFileReplacementGroup()
        active_replacements.stage(file_field, file_name, content)


class TranscriptSpeakerMapping(models.Model):
    """Durable editor mapping for raw anonymous transcript speaker labels."""

    class ReviewState(models.TextChoices):
        UNMAPPED = "unmapped", "Unmapped"
        APPROVED = "approved", "Approved"
        STALE = "stale", "Needs review"

    transcript = models.ForeignKey(Transcript, related_name="speaker_mappings", on_delete=models.CASCADE)
    speaker_label = models.CharField(max_length=256)
    contributor = models.ForeignKey(
        Contributor,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Reusable contributor target for this raw transcript speaker label.",
    )
    display_name = models.CharField(
        max_length=128,
        blank=True,
        help_text="One-off public name for this transcript speaker label.",
    )
    review_state = models.CharField(
        max_length=32,
        choices=ReviewState.choices,
        default=ReviewState.UNMAPPED,
    )
    source_artifact_fingerprint = models.CharField(max_length=64, blank=True)
    active = models.BooleanField(default=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("transcript_id", "-active", "speaker_label")
        constraints = [
            models.UniqueConstraint(
                fields=["transcript", "speaker_label"],
                name="unique_transcript_speaker_label",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.transcript_id}: {self.speaker_label}"

    @property
    def target_display_name(self) -> str:
        if self.contributor_id is not None and self.contributor is not None:
            return self.contributor.display_name
        return parsing.clean_speaker_label(self.display_name)

    def clean(self) -> None:
        super().clean()
        self.speaker_label = parsing.clean_speaker_label(self.speaker_label)
        self.display_name = parsing.clean_speaker_label(self.display_name)
        has_contributor = self.contributor_id is not None
        has_display_name = bool(self.display_name)
        if has_contributor and has_display_name:
            raise ValidationError(_("Choose either a contributor or a display name, not both."))
        if self.review_state == self.ReviewState.APPROVED and not (has_contributor or has_display_name):
            raise ValidationError(_("Approved speaker mappings need a contributor or display name."))

    def is_current_for_fingerprint(self, fingerprint: str) -> bool:
        return (
            self.active
            and self.review_state == self.ReviewState.APPROVED
            and self.source_artifact_fingerprint == fingerprint
        )
