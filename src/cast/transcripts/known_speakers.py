"""Pure known-speaker suggestion helpers."""

from collections.abc import Mapping
from fractions import Fraction

from . import parsing

KNOWN_SPEAKER_EDITOR_DECISION_FIELD = "editor_decision"
# Set when an editor takes a decision back: applying then clears the name it published.
KNOWN_SPEAKER_DECISION_WITHDRAWN_FIELD = "editor_decision_withdrawn"
KNOWN_SPEAKER_DECISION_APPROVE = "approve"
KNOWN_SPEAKER_DECISION_CORRECT = "correct"
KNOWN_SPEAKER_DECISION_REJECT = "reject"
RAW_DIARIZATION_LABELS_FIELD = "raw_diarization_labels"
MIXED_SPEAKERS_REASON = "mixed_speakers"
# Fallback label vote for sidecars without ``raw_diarization_labels``; mirrors
# Voxhelm's turn-corroboration thresholds.
LABEL_VOTE_MIN_VOTES = 5
LABEL_VOTE_MIN_SHARE = 0.9
# A guest split over several unmatched labels is named after the label that
# holds at least this share of the unmatched speech; the rest stay for review.
GUEST_LABEL_MIN_SHARE = Fraction(4, 5)


def normalize_editor_decision(decision: object) -> dict[str, str] | None:
    if not isinstance(decision, Mapping):
        return None
    action = decision.get("action")
    if not isinstance(action, str):
        return None
    if decision.get("speaker") is not None and not isinstance(decision.get("speaker"), str):
        return None
    if action == KNOWN_SPEAKER_DECISION_REJECT:
        return {"action": KNOWN_SPEAKER_DECISION_REJECT, "speaker": ""}
    if action not in {KNOWN_SPEAKER_DECISION_APPROVE, KNOWN_SPEAKER_DECISION_CORRECT}:
        return None
    speaker = parsing.clean_speaker_label(decision.get("speaker"))
    if not speaker:
        return None
    return {"action": str(action), "speaker": speaker}


def validate_sidecar(data: object) -> None:
    """Refuse malformed scalar discriminators before counting or applying suggestions."""
    if not isinstance(data, Mapping):
        return
    segments = data.get("segments", [])
    if not isinstance(segments, list):
        raise parsing.TranscriptArtifactError(
            "Invalid transcript JSON: speaker segments must be a list. Replace the artifact and reload."
        )
    for segment in segments:
        if not isinstance(segment, Mapping):
            continue  # Legacy non-record entries preserve their ignored review positions.
        for key in ("speaker", "raw_diarization_speaker", "speaker_accept_reason", "speaker_uncertain_reason"):
            value = segment.get(key)
            if value is not None and not isinstance(value, str):
                raise parsing.TranscriptArtifactError(
                    "Invalid transcript JSON: speaker label must be text. Replace the artifact and reload."
                )
        if "speaker_uncertain" in segment and not isinstance(segment["speaker_uncertain"], bool):
            raise parsing.TranscriptArtifactError(
                "Invalid transcript JSON: speaker uncertainty must be boolean. Replace the artifact and reload."
            )
        decision = segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD)
        if decision is not None and (
            not isinstance(decision, Mapping)
            or not isinstance(decision.get("action"), str)
            or (decision.get("speaker") is not None and not isinstance(decision.get("speaker"), str))
        ):
            raise parsing.TranscriptArtifactError(
                "Invalid transcript JSON: speaker decision is malformed. Replace the artifact and reload."
            )


def segment_has_reject_decision(segment: Mapping[str, object]) -> bool:
    decision = normalize_editor_decision(segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD))
    return bool(decision and decision["action"] == KNOWN_SPEAKER_DECISION_REJECT)


def set_editor_decision(segment: dict[str, object], decision: dict[str, str]) -> None:
    segment[KNOWN_SPEAKER_EDITOR_DECISION_FIELD] = decision
    segment.pop(KNOWN_SPEAKER_DECISION_WITHDRAWN_FIELD, None)


def segment_has_withdrawn_decision(segment: Mapping[str, object]) -> bool:
    return segment.get(KNOWN_SPEAKER_DECISION_WITHDRAWN_FIELD) is True


def raw_label_speakers(summary: Mapping[str, object], suggestions: list[dict]) -> dict[str, str | None]:
    """Map each raw diarization label to the known speaker it belongs to, or ``None``.

    Uses the ``raw_diarization_labels`` summary that Voxhelm 0.1.7 and later
    write. Older sidecars lack it; for those the map is rebuilt from the
    segments with the same vote Voxhelm uses: confident segments accepted on
    their own voiceprint (no accept reason) vote for their speaker, and a label
    belongs to a speaker when at least ``LABEL_VOTE_MIN_VOTES`` segments vote
    and ``LABEL_VOTE_MIN_SHARE`` of them agree.
    """
    labels = summary.get(RAW_DIARIZATION_LABELS_FIELD)
    if isinstance(labels, Mapping):
        mapped: dict[str, str | None] = {}
        for label, entry in labels.items():
            if not isinstance(label, str) or not isinstance(entry, Mapping):
                continue
            speaker = entry.get("speaker")
            mapped[label] = speaker if isinstance(speaker, str) and speaker else None
        return mapped

    votes: dict[str, dict[str, int]] = {}
    for segment in suggestions:
        label = segment.get("raw_diarization_speaker")
        if not isinstance(label, str) or not label:
            continue
        speaker_votes = votes.setdefault(label, {})
        speaker = segment.get("speaker")
        if speaker and not segment.get("speaker_uncertain") and not segment.get("speaker_accept_reason"):
            speaker_votes[speaker] = speaker_votes.get(speaker, 0) + 1
    fallback: dict[str, str | None] = {}
    for label, speaker_votes in votes.items():
        fallback[label] = None
        total = sum(speaker_votes.values())
        if not total:
            continue
        speaker, count = min(speaker_votes.items(), key=lambda item: (-item[1], item[0]))
        if total >= LABEL_VOTE_MIN_VOTES and count >= LABEL_VOTE_MIN_SHARE * total:
            fallback[label] = speaker
    return fallback


def raw_label_milliseconds(summary: Mapping[str, object]) -> dict[str, int]:
    """Speech per raw diarization label in whole milliseconds, from the sidecar summary.

    Reads the ``seconds`` of the ``raw_diarization_labels`` summary that Voxhelm
    0.1.7 and later write. Returns nothing unless every entry there is well
    formed and has a usable value (a finite, non-negative number), so a split
    guest is only named from complete durations.
    """
    labels = summary.get(RAW_DIARIZATION_LABELS_FIELD)
    if not isinstance(labels, Mapping):
        return {}
    durations: dict[str, int] = {}
    for label, entry in labels.items():
        if not isinstance(label, str) or not isinstance(entry, Mapping):
            return {}
        milliseconds = parsing.speaker_suggestion_start_ms(entry.get("seconds"))
        if milliseconds is None:
            return {}
        durations[label] = milliseconds
    return durations


def find_unmatched_label(
    label_speakers: Mapping[str, str | None], label_milliseconds: Mapping[str, int] | None = None
) -> str | None:
    """The diarization label of the one speaker no known speaker is tied to, else ``None``.

    That is the only unmatched label, or, when diarization split that speaker
    over several unmatched labels, the one holding at least
    ``GUEST_LABEL_MIN_SHARE`` of their speech in ``label_milliseconds``. Every
    unmatched label needs a duration there; otherwise nobody is named.
    """
    unmatched = [label for label, speaker in label_speakers.items() if speaker is None]
    if len(unmatched) == 1:
        return unmatched[0]
    if not unmatched or not label_milliseconds or any(label not in label_milliseconds for label in unmatched):
        return None
    durations = {label: label_milliseconds[label] for label in unmatched}
    total = sum(durations.values())
    dominant = max(unmatched, key=lambda label: durations[label])
    share = GUEST_LABEL_MIN_SHARE
    if total > 0 and durations[dominant] * share.denominator >= total * share.numerator:
        return dominant
    return None


def resolve_display_names(
    suggestions: list[dict],
    *,
    smooth: bool,
    label_names: Mapping[str, str] | None = None,
) -> list[str | None]:
    """Per-segment display speaker: confident as-is, uncertain smoothed.

    ``label_names`` names uncertain segments by their raw diarization label,
    for example a guest without a voice reference. Segments flagged as mixed
    speakers stay unnamed.

    Smoothing carries the previous confident speaker forward over uncertain
    segments, then backfills any leading uncertain run from the first
    confident speaker, so every segment between known speakers is attributed.
    """
    confident: list[str | None] = []
    for segment in suggestions:
        name = segment.get("speaker")
        if name and not segment.get("speaker_uncertain"):
            confident.append(name)
        else:
            label = segment.get("raw_diarization_speaker")
            mixed = segment.get("speaker_uncertain_reason") == MIXED_SPEAKERS_REASON
            confident.append(label_names.get(label) if label_names and isinstance(label, str) and not mixed else None)
    display_names: list[str | None]
    if not smooth:
        display_names = confident
    else:
        smoothed: list[str | None] = list(confident)
        last: str | None = None
        for position, name in enumerate(smoothed):
            if name is not None:
                last = name
            elif last is not None:
                smoothed[position] = last
        following: str | None = None
        for position in range(len(smoothed) - 1, -1, -1):
            if smoothed[position] is not None:
                following = smoothed[position]
            elif following is not None:
                smoothed[position] = following
        display_names = smoothed
    for position, segment in enumerate(suggestions):
        decision = normalize_editor_decision(segment.get(KNOWN_SPEAKER_EDITOR_DECISION_FIELD))
        if decision is None:
            continue
        display_names[position] = None if decision["action"] == KNOWN_SPEAKER_DECISION_REJECT else decision["speaker"]
    return display_names
