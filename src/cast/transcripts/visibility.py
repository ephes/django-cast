"""Episode visibility and approved speaker-label policy for transcript output."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist

from ..audio_access import _prime_candidate_restrictions, _view_restrictions
from . import dote, podlove, webvtt
from .parsing import clean_speaker_label

if TYPE_CHECKING:
    from ..models import Episode, Transcript

EDITOR_SPEAKER_PREVIEW_ATTR = "_cast_editor_speaker_preview"


def audio_transcript_diarization_disabled(audio: Any | None) -> bool:
    return getattr(audio, "transcript_diarization_mode", "") == "disabled"


def _episode_shows_speaker_labels(episode: Any) -> bool:
    """True for a live episode, or for a draft marked by ``editor_speaker_preview_episode``."""
    return bool(episode.live) or getattr(episode, EDITOR_SPEAKER_PREVIEW_ATTR, False) is True


def editor_speaker_preview_episode(page: Any, user: Any) -> Any | None:
    """Return the latest draft of an unpublished episode for an editor's speaker preview.

    Public speaker labels are limited to live episodes. An authenticated user who may
    edit an unpublished episode should still see the approved speaker names in its
    preview, so this returns the episode's latest revision (with its draft contributor
    assignments) marked to count as a speaker-label anchor. The marker lives only on
    this in-memory revision object; public, anonymous, and live-episode output is
    unchanged. Returns ``None`` for live pages, non-episodes, and users without edit
    permission. Callers must keep such responses out of shared caches.
    """
    from ..models import Episode

    specific = getattr(page, "specific", page)
    if not isinstance(specific, Episode) or specific.live:
        return None
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    if not specific.permissions_for_user(user).can_edit():
        return None
    draft = specific.get_latest_revision_as_object()
    setattr(draft, EDITOR_SPEAKER_PREVIEW_ATTR, True)
    return draft


def _episode_is_publicly_visible(episode: Any) -> bool:
    """Compatibility predicate; aggregate paths use the public queryset instead."""
    return not episode.get_view_restrictions().exists()


def public_speaker_labels_for_episode(episode: Any | None, *, audio: Any | None = None) -> set[str] | None:
    """Return public speaker labels for a live episode, or ``None`` without episode context."""
    if episode is None:
        return None
    if audio_transcript_diarization_disabled(audio):
        return set()

    from ..models import Episode

    episode = getattr(episode, "specific", episode)
    if not isinstance(episode, Episode):
        return None
    if audio is not None and episode.podcast_audio_id != getattr(audio, "pk", None):
        return set()
    if not _episode_shows_speaker_labels(episode):
        return set()
    return {
        label
        for assignment in episode.visible_contributor_assignments
        if (label := clean_speaker_label(assignment.display_name))
    }


def public_speaker_labels_for_transcript(transcript: Any, *, episode: Any | None = None) -> set[str] | None:
    """Return labels allowed for ``transcript``, or ``None`` without a live public anchor.

    With explicit episode context, the episode is authoritative. Without it,
    infer from all live episodes using the transcript's audio. Public views
    should use ``strict_public_speaker_labels_for_transcript`` so missing live
    anchors expose no speaker labels.
    """
    audio = getattr(transcript, "audio", None)
    if audio_transcript_diarization_disabled(audio):
        return set()
    explicit_labels = public_speaker_labels_for_episode(episode, audio=audio)
    if explicit_labels is not None:
        return explicit_labels | public_one_off_speaker_labels_for_transcript(transcript, episode=episode)

    episodes = getattr(audio, "episodes", None)
    if episodes is None:
        return None
    live_episodes = _public_episode_contexts_for_transcript(transcript)
    if not live_episodes:
        return None

    return _contributor_labels_for_episodes(live_episodes, audio=audio) | _one_off_speaker_labels_for_episodes(
        transcript, live_episodes
    )


def _contributor_labels_for_episodes(episodes: list[Any], *, audio: Any) -> set[str]:
    labels: set[str] = set()
    for episode in episodes:
        labels.update(public_speaker_labels_for_episode(episode, audio=audio) or set())
    return labels


def strict_public_speaker_labels_for_transcript(transcript: Any, *, episode: Any | None = None) -> set[str]:
    """Return labels allowed in public output, or an empty set without a live anchor."""
    return public_speaker_labels_for_transcript(transcript, episode=episode) or set()


def public_speaker_labels_for_audio(audio: Any, *, episode: Any | None = None) -> set[str] | None:
    if audio_transcript_diarization_disabled(audio):
        return set()
    explicit_labels = public_speaker_labels_for_episode(episode, audio=audio)
    if explicit_labels is not None:
        try:
            transcript = audio.transcript
        except (AttributeError, ObjectDoesNotExist, ValueError):
            return explicit_labels
        return explicit_labels | public_one_off_speaker_labels_for_transcript(transcript, episode=episode)
    try:
        transcript = audio.transcript
    except (AttributeError, ObjectDoesNotExist, ValueError):
        return None
    return public_speaker_labels_for_transcript(transcript)


def strict_public_speaker_labels_for_audio(audio: Any, *, episode: Any | None = None) -> set[str]:
    """Return labels allowed in public player output, or an empty set without a live anchor."""
    return public_speaker_labels_for_audio(audio, episode=episode) or set()


def public_episode_from_request(request: Any, *, transcript: Any) -> Any | None:
    episode_id = request.GET.get("episode_id")
    if episode_id is None:
        return None
    try:
        episode_id = int(episode_id)
    except (TypeError, ValueError):
        return None

    from ..models import Episode

    audio = getattr(transcript, "audio", None)
    return (
        Episode.objects.filter(pk=episode_id, live=True, podcast_audio=audio)
        .prefetch_related("contributor_assignments__contributor", "contributor_assignments__link")
        .first()
    )


def _public_episode_contexts_for_transcript(transcript: Any, *, episode: Any | None = None) -> list[Any] | None:
    from ..models import Episode

    audio = getattr(transcript, "audio", None)
    if audio_transcript_diarization_disabled(audio):
        return []

    if episode is not None:
        episode = getattr(episode, "specific", episode)
        if not isinstance(episode, Episode):
            return []
        if getattr(episode, "podcast_audio_id", None) != getattr(audio, "pk", None):
            return []
        return [episode] if _episode_shows_speaker_labels(episode) else []

    episodes = getattr(audio, "episodes", None)
    if episodes is None:
        return None
    try:
        candidates = list(
            episodes.filter(live=True)
            .public()
            .prefetch_related("contributor_assignments__contributor", "contributor_assignments__link")
        )
        _prime_candidate_restrictions(candidates)
        return [candidate for candidate in candidates if not _view_restrictions(candidate)]
    except (AttributeError, TypeError, ValueError):
        return None


def _current_mapping_rows(transcript: Any) -> list[Any]:
    try:
        fingerprint = transcript.mapping_fingerprint()
        rows = transcript.speaker_mappings.select_related("contributor").filter(
            active=True,
            review_state="approved",
            source_artifact_fingerprint=fingerprint,
        )
    except (AttributeError, TypeError, ValueError):
        return []
    return list(rows)


def _current_raw_speaker_labels(transcript: Any) -> set[str]:
    try:
        speaker_labels = transcript.get_speaker_labels()
    except (AttributeError, TypeError, ValueError):
        return set()
    return {label for speaker_label in speaker_labels if (label := clean_speaker_label(speaker_label))}


def _raw_labels_for_one_off_names(transcript: Any, rows: list[Any]) -> set[str]:
    """Return the raw labels that one-off names in ``rows`` must not repeat.

    Reading them opens every public transcript file, on remote storage a request
    each. Names of contributors are never compared with raw labels, so without a
    one-off name there is nothing to read.
    """
    if any(row.contributor_id is None and clean_speaker_label(row.display_name) for row in rows):
        return _current_raw_speaker_labels(transcript)
    return set()


def _public_contributor_ids(episodes: list[Any]) -> set[int]:
    contributor_ids = set()
    for episode in episodes:
        for assignment in episode.visible_contributor_assignments:
            if assignment.contributor_id is not None:
                contributor_ids.add(assignment.contributor_id)
    return contributor_ids


def public_one_off_speaker_labels_for_transcript(transcript: Any, *, episode: Any | None = None) -> set[str]:
    episodes = _public_episode_contexts_for_transcript(transcript, episode=episode)
    return _one_off_speaker_labels_for_episodes(transcript, episodes)


def _one_off_speaker_labels_for_episodes(transcript: Any, episodes: list[Any] | None) -> set[str]:
    if not episodes:
        return set()
    rows = _current_mapping_rows(transcript)
    return _one_off_speaker_labels(_raw_labels_for_one_off_names(transcript, rows), rows)


def _one_off_speaker_labels(raw_speaker_labels: set[str], rows: list[Any]) -> set[str]:
    return {
        label
        for row in rows
        if row.contributor_id is None
        and (label := clean_speaker_label(row.display_name))
        and label not in raw_speaker_labels
    }


def public_speaker_mapping_for_transcript(transcript: Any, *, episode: Any | None = None) -> dict[str, str]:
    """Return approved read-time speaker-label replacements for a public context."""
    episodes = _public_episode_contexts_for_transcript(transcript, episode=episode)
    if not episodes:
        return {}
    rows = _current_mapping_rows(transcript)
    return _speaker_mapping(_public_contributor_ids(episodes), _raw_labels_for_one_off_names(transcript, rows), rows)


def _speaker_mapping(contributor_ids: set[int], raw_speaker_labels: set[str], rows: list[Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for row in rows:
        source_label = clean_speaker_label(row.speaker_label)
        if not source_label:
            continue
        target_label = ""
        if row.contributor_id is not None:
            contributor = row.contributor
            if row.contributor_id in contributor_ids and contributor is not None and contributor.visible:
                target_label = clean_speaker_label(contributor.display_name)
        else:
            target_label = clean_speaker_label(row.display_name)
            if target_label in raw_speaker_labels:
                target_label = ""
        if target_label:
            mapping[source_label] = target_label
    return mapping


def speaker_preview_policy(
    transcript: Transcript, *, episode: Episode | None, speaker_labels: list[str]
) -> tuple[dict[str, str], set[str]]:
    """Return preview replacements and allowed names from the same approved rows."""
    episodes = _public_episode_contexts_for_transcript(transcript, episode=episode)
    if not episodes:
        return {}, set()
    raw_speaker_labels = set(speaker_labels)
    rows = _current_mapping_rows(transcript)
    mapping = _speaker_mapping(_public_contributor_ids(episodes), raw_speaker_labels, rows)
    allowed = _contributor_labels_for_episodes(episodes, audio=transcript.audio)
    allowed.update(_one_off_speaker_labels(raw_speaker_labels, rows))
    return mapping, allowed


def apply_public_speaker_mapping_to_podlove_data(
    data: dict[str, Any], transcript: Any, *, episode: Any | None = None
) -> dict[str, Any]:
    return podlove.apply_speaker_mapping_to_podlove_data(
        data, public_speaker_mapping_for_transcript(transcript, episode=episode)
    )


def apply_public_speaker_mapping_to_dote_data(
    data: dict[str, Any], transcript: Any, *, episode: Any | None = None
) -> dict[str, Any]:
    return dote.apply_speaker_mapping_to_dote_data(
        data, public_speaker_mapping_for_transcript(transcript, episode=episode)
    )


def apply_public_speaker_mapping_to_webvtt_content(
    content: str, transcript: Any, *, episode: Any | None = None
) -> str:
    return webvtt.apply_speaker_mapping_to_webvtt_content(
        content,
        public_speaker_mapping_for_transcript(transcript, episode=episode),
    )
