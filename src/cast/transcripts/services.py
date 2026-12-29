"""Transcript orchestration services that operate on model instances."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import models, router, transaction
from django.utils import timezone

from cast.file_replacement import StagedFileReplacementGroup
from cast.media_derivation import save_transcript_with_derivations

from . import dote, interchange, known_speakers, parsing, podlove, speaker_samples, voice_references, webvtt
from .visibility import _current_mapping_rows

if TYPE_CHECKING:
    from cast.models.contributors import Contributor
    from cast.models.transcript import Transcript, TranscriptSpeakerMapping


_save_derived_artifacts = partial(save_transcript_with_derivations, preserve_source_fingerprint=True)
"""Save rewritten public artifacts without treating them as newly received."""


EDITOR_ARTIFACT_FIELDS = ("podlove", "dote", "vtt", "speakers", "corrections")


class TranscriptEditConflict(ValueError):
    """The artifacts changed after an editor read them."""


def validate_json_artifact(transcript: Transcript, field_name: str) -> None:
    field = getattr(transcript, field_name)
    if not field:
        return
    try:
        with field.storage.open(field.name, "rb") as file:
            data = parsing.load_json_artifact(file)
            if field_name == "speakers":
                known_speakers.validate_sidecar(data)
    except (OSError, json.JSONDecodeError):
        # Preserve the established missing/malformed-syntax behavior.
        return


def validate_editor_artifacts(transcript: Transcript) -> None:
    """Strictly decode every JSON source/sidecar before editorial mutations."""
    for field in ("podlove", "dote", "speakers", "corrections"):
        validate_json_artifact(transcript, field)


def artifact_state(transcript: Transcript) -> dict[str, Any]:
    return {
        "audio_id": transcript.audio_id,
        "source_fingerprint": transcript.source_fingerprint,
        **{name: getattr(transcript, name).name or "" for name in EDITOR_ARTIFACT_FIELDS},
    }


def artifact_revision(transcript: Transcript) -> str:
    return hashlib.sha256(json.dumps(artifact_state(transcript), sort_keys=True).encode()).hexdigest()


def transcript_revision(transcript: Transcript) -> str:
    """The state of a transcript for clients that replace it: its files and the names editors gave to voices.

    Such a name is only in the speaker mapping and gets lost with the files. A label that is
    the name of its contributor does not count, because django-cast assigns it by itself.
    """
    revision = artifact_revision(transcript)
    names = sorted(
        (row.speaker_label, row.contributor_id or 0, row.display_name)
        for row in _current_mapping_rows(transcript)
        if row.contributor is None or parsing.clean_speaker_label(row.contributor.display_name) != row.speaker_label
    )
    return hashlib.sha256(json.dumps([revision, names]).encode()).hexdigest() if names else revision


def save_editor_artifacts(
    transcript: Transcript,
    replacements: StagedFileReplacementGroup,
    expected: dict[str, Any],
    *,
    save: Callable[..., None] = _save_derived_artifacts,
) -> None:
    """Condition the final transition on the reviewed immutable file references.

    UPDATE performs the comparison while obtaining the database write lock, so
    even SQLite never has to upgrade a read transaction to a write transaction.
    Only files actually staged by this edit are saved.
    """
    using = router.db_for_write(type(transcript), instance=transcript)
    condition = models.Q(pk=transcript.pk)
    for field, value in expected.items():
        match = models.Q(**{field: value})
        if field in EDITOR_ARTIFACT_FIELDS and not value:
            match |= models.Q(**{f"{field}__isnull": True})
        condition &= match
    try:
        with transaction.atomic(using=using):
            matched = (
                type(transcript)
                .objects.using(using)
                .filter(condition)
                .update(source_fingerprint=models.F("source_fingerprint"))
            )
            if not matched:
                raise TranscriptEditConflict("Reload the transcript; its artifacts changed while you were editing.")
            replacements.save_model(
                transcript,
                using=using,
                update_fields=list({replacement.field.field.name for replacement in replacements.replacements}),
                save=save,
            )
    except Exception:
        replacements.rollback()
        raise


def add_missing_feed_formats(transcript: Transcript, *, dry_run: bool = False) -> list[str]:
    """Make the WebVTT and DOTe files that are missing from the stored Podlove file.

    Returns the names of the added formats, also for a dry run, which writes nothing.
    Files that exist are not touched. Raises ``TranscriptArtifactError`` if the Podlove
    file has no text with times, and ``OSError`` if it cannot be read.
    """
    missing = [name for name in ("vtt", "dote") if not getattr(transcript, name)]
    if not missing or not transcript.podlove:
        return []
    expected = artifact_state(transcript)
    with transcript.podlove.storage.open(transcript.podlove.name or "", "rb") as file:
        content = parsing.read_bounded_artifact(
            file,
            max_bytes=parsing.MAX_STORED_TRANSCRIPT_JSON_BYTES,
            limit_message="The transcript exceeds 10 MiB.",
        )
    artifacts = interchange.write_artifacts(interchange.read_transcript(bytes(content)))
    if dry_run:
        return missing

    def save(instance: Transcript, *, update_fields: list[str], **kwargs: Any) -> None:
        _save_derived_artifacts(instance, update_fields=[*update_fields, "source_fingerprint"], **kwargs)

    # The words and names are the ones already reviewed: approved speakers stay approved.
    transcript.source_fingerprint = transcript.mapping_fingerprint()
    replacements = StagedFileReplacementGroup()
    for name in missing:
        suffix = "vtt" if name == "vtt" else "dote.json"
        replacements.stage(getattr(transcript, name), f"audio-{transcript.audio_id}.{suffix}", artifacts[name])
    save_editor_artifacts(transcript, replacements, expected, save=save)
    return missing


def sync_speaker_mappings(transcript: Transcript, *, using: str | None = None) -> Counter[str]:
    """Synchronize durable anonymous-speaker mapping rows with raw artifacts.

    Approved rows stay current while their fingerprint equals
    ``transcript.mapping_fingerprint()``, the hash of the artifacts as received;
    speaker application and label rewrites do not change it. A label that is the
    name of exactly one contributor of the audio's episodes is assigned to them
    (see ``_assign_contributors_by_name``, which also explains the counts).
    """
    if transcript.pk is None:
        return Counter()
    if using is None:
        using = router.db_for_write(type(transcript), instance=transcript)
    with transaction.atomic(using=using):
        # Serialize discovery before taking any snapshot, including on SQLite.
        type(transcript).objects.using(using).filter(pk=transcript.pk).update(
            source_fingerprint=models.F("source_fingerprint")
        )
        current = type(transcript).objects.using(using).get(pk=transcript.pk)
        _sync_speaker_mappings(current, using=using)
        return _assign_contributors_by_name(current, using=using)


def _assign_contributors_by_name(transcript: Transcript, *, using: str) -> Counter[str]:
    """Tie each label that names one contributor to that person, so the name follows a rename.

    Applied speakers are stored by name. Such a name is public while a visible
    contributor of the episode has it, so approving the row changes no output
    until the contributor is renamed. A decision for somebody else is kept.

    Counts the active labels: ``current`` (already approved), ``assigned``,
    ``ambiguous`` (several contributors have the name), ``kept`` (an older
    decision for somebody else needs a review) and ``unmatched`` (no visible
    contributor has the name).
    """
    from cast.models.contributors import Contributor

    contributors_by_name: dict[str, list[Contributor]] = {}
    for contributor in (
        Contributor.objects.using(using)
        .filter(episode_assignments__episode__podcast_audio_id=transcript.audio_id)
        .distinct()
    ):
        contributors_by_name.setdefault(parsing.clean_speaker_label(contributor.display_name), []).append(contributor)

    fingerprint = transcript.mapping_fingerprint()
    counts: Counter[str] = Counter()
    mappings = transcript.speaker_mappings.using(using)
    for mapping in mappings.filter(active=True):
        named = contributors_by_name.get(mapping.speaker_label, [])
        if mapping.is_current_for_fingerprint(fingerprint):
            counts["current"] += 1
        elif len(named) > 1:
            counts["ambiguous"] += 1
        elif not named or not named[0].visible:
            counts["unmatched"] += 1
        elif mapping.display_name or mapping.contributor_id not in (None, named[0].pk):
            counts["kept"] += 1
        else:
            counts["assigned"] += 1
            mappings.filter(pk=mapping.pk).update(
                contributor=named[0],
                review_state=mapping.ReviewState.APPROVED,
                reviewed_at=timezone.now(),
                source_artifact_fingerprint=fingerprint,
            )
    return counts


def _sync_speaker_mappings(transcript: Transcript, *, using: str) -> None:
    mapping_model = transcript.speaker_mappings.model
    ReviewState = mapping_model.ReviewState
    mappings = mapping_model.objects.using(using)
    speaker_labels = get_speaker_labels(transcript, strict=True)
    seen_labels = set(speaker_labels)
    fingerprint = transcript.mapping_fingerprint()
    now = timezone.now()
    existing_mappings = {
        mapping.speaker_label: mapping for mapping in mappings.select_for_update().filter(transcript_id=transcript.pk)
    }

    for speaker_label in speaker_labels:
        mapping = existing_mappings.get(speaker_label)
        if mapping is None:
            mapping, _ = mappings.get_or_create(
                transcript_id=transcript.pk,
                speaker_label=speaker_label,
                defaults={"source_artifact_fingerprint": fingerprint, "last_seen": now},
            )
        update_fields = []
        if not mapping.active:
            mapping.active = True
            update_fields.append("active")
        if mapping.last_seen != now:
            mapping.last_seen = now
            update_fields.append("last_seen")
        if mapping.review_state == ReviewState.APPROVED:
            if mapping.contributor_id is None and not mapping.display_name:
                mapping.review_state = ReviewState.STALE
                update_fields.append("review_state")
            elif mapping.source_artifact_fingerprint != fingerprint:
                mapping.review_state = ReviewState.STALE
                update_fields.append("review_state")
        elif mapping.source_artifact_fingerprint != fingerprint:
            mapping.source_artifact_fingerprint = fingerprint
            update_fields.append("source_artifact_fingerprint")
        if update_fields:
            mapping.save(update_fields=update_fields, using=using)

    for speaker_label, mapping in existing_mappings.items():
        if speaker_label in seen_labels:
            continue
        update_fields = []
        if mapping.active:
            mapping.active = False
            update_fields.append("active")
        # In the same artifacts the label can come back, for example when an editor
        # clears a speaker's last passage and names it again. It is the same person then.
        if mapping.review_state == ReviewState.APPROVED and mapping.source_artifact_fingerprint != fingerprint:
            mapping.review_state = ReviewState.STALE
            update_fields.append("review_state")
        if update_fields:
            mapping.save(update_fields=update_fields, using=using)


class SpeakerMappingDecision(NamedTuple):
    """Who an editor says a raw speaker label is: a contributor, a one-off name, or nobody yet."""

    mapping: TranscriptSpeakerMapping
    contributor: Contributor | None
    display_name: str


def record_speaker_mapping_decisions(decisions: Iterable[SpeakerMappingDecision]) -> int:
    """Store reviewed speaker names for the current artifacts and return how many rows changed.

    The counterpart of ``sync_speaker_mappings``: a name approves the row for the
    transcript's current fingerprint, no name sets it back to unmapped. A stale
    row left empty stays stale, so it keeps asking for a review.
    """
    changed = 0
    now = timezone.now()
    fingerprints_by_transcript_id: dict[int, str] = {}
    for mapping, contributor, display_name in decisions:
        ReviewState = type(mapping).ReviewState
        named = contributor is not None or bool(display_name)
        if not named and mapping.review_state == ReviewState.STALE:
            continue
        if mapping.transcript_id not in fingerprints_by_transcript_id:
            fingerprints_by_transcript_id[mapping.transcript_id] = mapping.transcript.mapping_fingerprint()
        next_values = {
            "contributor": contributor,
            "display_name": display_name,
            "review_state": ReviewState.APPROVED if named else ReviewState.UNMAPPED,
            "reviewed_at": now if named else None,
            "source_artifact_fingerprint": fingerprints_by_transcript_id[mapping.transcript_id],
            "active": True,
        }
        update_fields = []
        for field_name, value in next_values.items():
            if getattr(mapping, field_name) != value:
                setattr(mapping, field_name, value)
                update_fields.append(field_name)
        if update_fields:
            mapping.full_clean()
            mapping.save(update_fields=update_fields)
            changed += 1
    return changed


def resolve_unreferenced_contributor_name(transcript: Transcript, sent_names: Collection[str]) -> str | None:
    """Name of the one episode contributor Voxhelm got no voice reference for.

    The episode is the one the transcript's audio belongs to; an audio shared
    by several episodes has no unambiguous contributor list. Contributors are
    compared by display name with ``sent_names``, the sidecar's
    ``known_speakers`` list of everyone references were sent for. A contributor
    renamed since then is recognized by the label assigned to them. Exactly one
    contributor must be missing from the list, and that contributor must be
    visible, because the name is published. Nobody is named when a sent name
    belongs to no contributor, which may be the missing one's former name, or to
    several.
    """
    episodes = list(transcript.audio.episodes.all())
    if len(episodes) != 1:
        return None
    contributors = {
        assignment.contributor_id: assignment.contributor
        for assignment in episodes[0].contributor_assignments.select_related("contributor")
        if assignment.contributor_id is not None
    }
    names = [(contributor.display_name, pk) for pk, contributor in contributors.items()]
    names += [
        (row.speaker_label, row.contributor_id)
        for row in _current_mapping_rows(transcript)
        if row.contributor_id in contributors
    ]
    ids_by_name = {sent_name: {pk for name, pk in names if name == sent_name} for sent_name in sent_names}
    if any(len(ids) != 1 for ids in ids_by_name.values()):
        return None
    referenced_ids = {pk for ids in ids_by_name.values() for pk in ids}
    unreferenced = [contributor for pk, contributor in contributors.items() if pk not in referenced_ids]
    if len(unreferenced) != 1 or not unreferenced[0].visible:
        return None
    return unreferenced[0].display_name


def resolve_unreferenced_label_names(transcript: Transcript, suggestions: list[dict]) -> dict[str, str]:
    """Name the one unmatched diarization label after the one contributor without a reference.

    A guest without a voice reference gets no suggestions from Voxhelm, but
    diarization still separates them as a label that no known speaker is tied
    to. When exactly one such contributor exists, every speaker references were
    sent for is tied to a label of their own, and exactly one label is
    unmatched, they are the same person. Diarization often splits a guest over
    several unmatched labels; then the one holding most of their speech (see
    ``known_speakers.find_unmatched_label``) is named and the small ones stay
    blank for review, because they can be stray fragments of a known speaker.
    Any other combination names nobody.
    """
    summary = transcript.get_speaker_suggestion_summary()
    label_speakers = known_speakers.raw_label_speakers(summary, suggestions)
    label = known_speakers.find_unmatched_label(label_speakers, known_speakers.raw_label_milliseconds(summary))
    if label is None:
        return {}
    sent_names = summary.get("known_speakers")
    if not isinstance(sent_names, list):
        return {}
    sent = {name for name in sent_names if isinstance(name, str)}
    if not sent <= {speaker for speaker in label_speakers.values() if speaker}:
        return {}
    name = resolve_unreferenced_contributor_name(transcript, sent)
    return {label: name} if name else {}


def read_editor_webvtt(transcript: Transcript) -> str | None:
    """Load the referenced WebVTT before staging any speaker changes."""
    field = transcript.vtt
    name = field.name
    if not name:
        return None
    try:
        with field.storage.open(name, "rb") as file:
            return parsing.read_bounded_artifact(
                file,
                max_bytes=parsing.MAX_EDITOR_WEBVTT_BYTES,
                limit_message="Stored WebVTT exceeds 10 MiB. Replace the artifact and reload.",
            ).decode("utf-8")
    except (OSError, ValueError) as error:
        raise parsing.TranscriptArtifactError("Could not read WebVTT. Replace the artifact and reload.") from error


def stage_webvtt_speaker_changes(
    transcript: Transcript,
    content: str,
    names: Mapping[int, str],
    rejected: set[int],
    *,
    replacements: StagedFileReplacementGroup,
) -> int:
    matched = 0
    changed = False
    if rejected:
        content, matched, changed = webvtt.clear_suggestions_from_content(content, rejected)
    if names:
        content, applied, labeled = webvtt.apply_suggestions_to_content(content, names)
        matched += applied
        changed |= labeled
    if changed:
        transcript._save_text_file("vtt", content, replacements=replacements)
    return matched


def validate_speaker_destination_times(transcript: Transcript, starts: set[int], *, vtt_content: str | None) -> None:
    """Require at most one destination per selected millisecond in each format."""
    podlove_data = transcript._load_transcript_json("podlove")
    records = podlove_data.get("transcripts")
    if isinstance(records, list):
        counts = Counter(podlove.segment_start_ms(row) for row in records if isinstance(row, dict))
        if any(count > 1 and start in starts for start, count in counts.items()):
            raise parsing.TranscriptArtifactError("Speaker destination has ambiguous start times. Replace and reload.")
    # Existing text correspondence checks use the same destination identities.
    # These transforms touch only the loaded copies, before any file is staged.
    try:
        texts = dict.fromkeys(starts, "")
        dote.set_texts(transcript._load_transcript_json("dote"), texts)
        if vtt_content is not None:
            webvtt.set_texts_in_content(vtt_content, texts)
    except ValueError as error:
        raise parsing.TranscriptArtifactError(
            "Speaker destination has ambiguous start times. Replace and reload."
        ) from error


def resolve_speaker_application(
    transcript: Transcript, suggestions: list[dict], *, smooth: bool
) -> tuple[dict[int, str], set[int]]:
    """Resolve names and passages to clear by normalized start before any file writes.

    A passage is cleared when no name resolves for it and an editor rejected the
    name or took an earlier decision back.
    """
    podlove.validate_edit_times(transcript._load_transcript_json("podlove"))
    segments_by_start: dict[int, dict] = {}
    for segment in suggestions:
        start_ms = parsing.speaker_suggestion_start_ms(segment.get("start"))
        if start_ms is None:
            continue
        if start_ms in segments_by_start:
            raise parsing.TranscriptArtifactError("Speaker suggestions have ambiguous rounded start times. Reload.")
        segments_by_start[start_ms] = segment
    starts = sorted(segments_by_start)
    admitted = [segments_by_start[start_ms] for start_ms in starts]
    display_names = known_speakers.resolve_display_names(
        admitted, smooth=smooth, label_names=resolve_unreferenced_label_names(transcript, admitted)
    )
    names_by_start_ms: dict[int, str] = {}
    rejected_start_ms: set[int] = set()
    for start_ms, segment, name in zip(starts, admitted, display_names):
        if name:
            names_by_start_ms[start_ms] = name
        elif known_speakers.segment_has_reject_decision(segment) or known_speakers.segment_has_withdrawn_decision(
            segment
        ):
            rejected_start_ms.add(start_ms)
    return names_by_start_ms, rejected_start_ms


def apply_known_speaker_suggestions(transcript: Transcript, *, smooth: bool = True) -> int:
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
    label holds most of the unmatched speech, the uncertain segments on that
    label get the contributor's name. Segments flagged as
    mixed speakers are not named by that rule; with ``smooth=True`` the usual
    smoothing still fills them like any other remaining gap.

    Explicit per-segment editor decisions stored in the private sidecar
    take precedence over the confident/smoothed result. Rejected segments
    clear any existing public speaker label for that start time. So do segments
    whose decision was withdrawn, unless a name resolves for them without it.

    The raw Voxhelm metadata in the private ``speakers`` sidecar is
    preserved, so the raw per-segment candidates and uncertainty flags stay
    available for audit and re-application. Returns the number of public
    transcript entries matched across stored formats.
    """
    validate_editor_artifacts(transcript)
    expected = artifact_state(transcript)
    vtt_content = read_editor_webvtt(transcript)
    names_by_start_ms, rejected_start_ms = resolve_speaker_application(
        transcript, transcript.get_speaker_suggestions(), smooth=smooth
    )
    validate_speaker_destination_times(transcript, set(names_by_start_ms) | rejected_start_ms, vtt_content=vtt_content)
    if not names_by_start_ms and not rejected_start_ms:
        return 0
    replacements = StagedFileReplacementGroup()
    try:
        applied = transcript._clear_suggestions_from_podlove(rejected_start_ms, replacements=replacements)
        applied += transcript._clear_suggestions_from_dote(rejected_start_ms, replacements=replacements)
        if names_by_start_ms:
            applied += transcript._apply_suggestions_to_podlove(names_by_start_ms, replacements=replacements)
            applied += transcript._apply_suggestions_to_dote(names_by_start_ms, replacements=replacements)
        if vtt_content is not None:
            applied += stage_webvtt_speaker_changes(
                transcript, vtt_content, names_by_start_ms, rejected_start_ms, replacements=replacements
            )
        if applied:
            save_editor_artifacts(transcript, replacements, expected)
    except Exception:
        replacements.rollback()
        raise
    return applied


def save_known_speaker_editor_decisions(
    transcript: Transcript,
    decisions_by_position: Mapping[int, Mapping[str, str] | None],
) -> int:
    """Persist per-segment editor decisions in the private sidecar.

    Decisions are additive metadata on each segment. Raw Voxhelm fields
    such as ``speaker``, ``speaker_uncertain``, candidate lists, confidence,
    margin, and raw diarization labels are never overwritten. A withdrawn
    decision leaves a marker, because applying is a separate step and has to
    clear the name the decision may have published.
    """
    validate_editor_artifacts(transcript)
    expected = artifact_state(transcript)
    data = transcript.speakers_data
    segments = data.get("segments")
    if not isinstance(segments, list):
        return 0
    changed = 0
    suggestion_position = -1
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        suggestion_position += 1
        if suggestion_position not in decisions_by_position:
            continue
        decision = known_speakers.normalize_editor_decision(decisions_by_position[suggestion_position])
        existing_decision = known_speakers.normalize_editor_decision(
            segment.get(known_speakers.KNOWN_SPEAKER_EDITOR_DECISION_FIELD)
        )
        if decision is None:
            if known_speakers.KNOWN_SPEAKER_EDITOR_DECISION_FIELD in segment:
                del segment[known_speakers.KNOWN_SPEAKER_EDITOR_DECISION_FIELD]
                if existing_decision is not None:  # an invalid entry never published a name
                    segment[known_speakers.KNOWN_SPEAKER_DECISION_WITHDRAWN_FIELD] = True
                changed += 1
            continue
        if existing_decision == decision:
            continue
        known_speakers.set_editor_decision(segment, decision)
        changed += 1
    if not changed:
        return 0
    names, rejected = resolve_speaker_application(
        transcript, [segment for segment in segments if isinstance(segment, dict)], smooth=False
    )
    validate_speaker_destination_times(transcript, set(names) | rejected, vtt_content=read_editor_webvtt(transcript))
    replacements = StagedFileReplacementGroup()
    try:
        transcript._write_speakers_data(data, replacements=replacements)
        save_editor_artifacts(transcript, replacements, expected, save=save_transcript_with_derivations)
    except Exception:
        replacements.rollback()
        raise
    return changed


def rewrite_speaker_labels(transcript: Transcript, mapping: Mapping[str, str]) -> bool:
    """Rewrite speaker labels in stored transcript artifacts.

    The mapping is destructive: matching Podlove ``speaker``/``voice``,
    DOTe ``speakerDesignation``, and WebVTT voice-label values are replaced
    in-place. A renamed WebVTT ``Speaker N:`` cue prefix becomes a
    closed ``<v Name>Name: ...</v>`` voice span; renaming it again
    replaces the repeated ``Name:`` as well.
    """
    validate_editor_artifacts(transcript)
    expected = artifact_state(transcript)
    cleaned_mapping: dict[str, str] = {}
    for source, target in mapping.items():
        source_label = parsing.clean_speaker_label(source)
        target_label = parsing.clean_speaker_label(target)
        if source_label and target_label and source_label != target_label:
            cleaned_mapping[source_label] = target_label
    if not cleaned_mapping:
        return False

    vtt_content = read_editor_webvtt(transcript)
    changed_fields = []
    replacements = StagedFileReplacementGroup()
    try:
        podlove_data = transcript._load_transcript_json("podlove")
        if podlove.rewrite_speakers(podlove_data, cleaned_mapping):
            transcript._save_json_file("podlove", podlove_data, replacements=replacements)
            changed_fields.append("podlove")

        dote_data = transcript._load_transcript_json("dote")
        if dote.rewrite_speakers(dote_data, cleaned_mapping):
            transcript._save_json_file("dote", dote_data, replacements=replacements)
            changed_fields.append("dote")

        if vtt_content is not None:
            rewritten_vtt_content, vtt_changed = webvtt.rewrite_speakers(vtt_content, cleaned_mapping)
            if vtt_changed:
                transcript._save_text_file("vtt", rewritten_vtt_content, replacements=replacements)
                changed_fields.append("vtt")

        if not changed_fields:
            return False
        save_editor_artifacts(transcript, replacements, expected)
    except Exception:
        replacements.rollback()
        raise
    return True


def get_speaker_labels(transcript: Transcript, *, strict: bool = False) -> list[str]:
    """Return unique labels, refusing malformed JSON sources during synchronization."""
    labels = set()
    for field, collection, label_fields in (
        ("podlove", "transcripts", ("speaker", "voice")),
        ("dote", "lines", ("speakerDesignation",)),
    ):
        data = transcript._load_transcript_json(field, strict=strict)
        records = data.get(collection, [])
        if not isinstance(records, list):
            if strict:
                raise parsing.TranscriptArtifactError(f"Expected an array at {collection} in {field} transcript JSON.")
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            for label_field in label_fields:
                if label := parsing.clean_speaker_label(record.get(label_field)):
                    labels.add(label)
    if transcript.vtt:
        labels.update(webvtt.get_speaker_labels(transcript._load_text_file("vtt")))
    return sorted(labels)


def get_speaker_samples(
    transcript: Transcript,
    *,
    limit: int = speaker_samples.SPEAKER_SAMPLE_LIMIT,
    max_chars: int = speaker_samples.SPEAKER_SAMPLE_MAX_CHARS,
    min_chars: int = speaker_samples.SPEAKER_SAMPLE_MIN_CHARS,
    min_words: int = speaker_samples.SPEAKER_SAMPLE_MIN_WORDS,
) -> dict[str, list[speaker_samples.TranscriptSpeakerSample]]:
    # Guard before touching transcript files: degenerate arguments must not
    # trigger file IO, matching the pre-extraction model behavior.
    if limit <= 0:
        return {}
    podlove_data = transcript._load_transcript_json("podlove")
    dote_data = transcript._load_transcript_json("dote")
    return speaker_samples.get_speaker_samples(
        podlove_data,
        dote_data,
        limit=limit,
        max_chars=max_chars,
        min_chars=min_chars,
        min_words=min_words,
    )


def get_voice_reference_candidates(
    transcript: Transcript,
    *,
    target_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_TARGET_SECONDS,
    min_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_MIN_SECONDS,
    max_gap_seconds: Decimal = voice_references.VOICE_REFERENCE_CANDIDATE_MAX_GAP_SECONDS,
    limit_per_speaker: int = voice_references.VOICE_REFERENCE_CANDIDATE_LIMIT,
) -> list[voice_references.TranscriptVoiceReferenceCandidate]:
    # Guard before touching transcript files: degenerate arguments must not
    # trigger file IO, matching the pre-extraction model behavior.
    if limit_per_speaker <= 0:
        return []
    target_seconds = parsing.quantize_seconds(Decimal(str(target_seconds)))
    min_seconds = parsing.quantize_seconds(Decimal(str(min_seconds)))
    max_gap_seconds = parsing.quantize_seconds(Decimal(str(max_gap_seconds)))
    if target_seconds <= 0 or min_seconds <= 0 or max_gap_seconds < 0:
        return []
    podlove_data = transcript._load_transcript_json("podlove")
    return voice_references.get_candidates(
        podlove_data,
        target_seconds=target_seconds,
        min_seconds=min_seconds,
        max_gap_seconds=max_gap_seconds,
        limit_per_speaker=limit_per_speaker,
    )
