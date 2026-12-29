"""What leaves the site from a stored transcript.

Every public reader takes the same path: read the artifact within its byte
limit, apply the approved speaker names, then remove every label that is not
public in the given episode context (see ``visibility``). Raw artifact data
must not reach a response any other way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.db.models.fields.files import FieldFile

from ..storage_errors import is_storage_failure
from . import dote, parsing, podlove, webvtt
from .visibility import (
    apply_public_speaker_mapping_to_dote_data,
    apply_public_speaker_mapping_to_podlove_data,
    apply_public_speaker_mapping_to_webvtt_content,
    strict_public_speaker_labels_for_transcript,
)

if TYPE_CHECKING:
    from ..models import Audio, Transcript


def read_json_object(field: FieldFile) -> dict[str, Any]:
    """Read a stored Podlove or DOTe file.

    Raises ``OSError`` for a missing file and ``json.JSONDecodeError`` or
    ``TranscriptArtifactError`` for content that is no usable JSON object.
    """
    with field.storage.open(field.name or "", "rb") as file:
        data = parsing.read_json_artifact(file)
    if not isinstance(data, dict):
        raise parsing.TranscriptArtifactError("Expected a transcript JSON object.")
    return data


def read_webvtt(field: FieldFile) -> str:
    """Read a stored WebVTT file with normalized newlines.

    Raises ``OSError`` for a missing file and ``TranscriptArtifactError`` for
    one that is too large or not UTF-8.
    """
    with field.storage.open(field.name or "", "rb") as file:
        content = parsing.read_bounded_artifact(
            file,
            max_bytes=parsing.MAX_EDITOR_WEBVTT_BYTES,
            limit_message="Stored WebVTT exceeds 10 MiB.",
        )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise parsing.TranscriptArtifactError("Stored WebVTT is not UTF-8.") from error
    return text.replace("\r\n", "\n").replace("\r", "\n")


def public_podlove_data(data: dict[str, Any], transcript: Transcript, *, episode: Any | None = None) -> dict[str, Any]:
    """Return Podlove ``data`` with approved names and without labels that are not public."""
    data = apply_public_speaker_mapping_to_podlove_data(data, transcript, episode=episode)
    return podlove.sanitize_podlove_data(
        data, strict_public_speaker_labels_for_transcript(transcript, episode=episode)
    )


def public_dote_data(data: dict[str, Any], transcript: Transcript, *, episode: Any | None = None) -> dict[str, Any]:
    """Return DOTe ``data`` with approved names and without labels that are not public."""
    data = apply_public_speaker_mapping_to_dote_data(data, transcript, episode=episode)
    return dote.sanitize_dote_data(data, strict_public_speaker_labels_for_transcript(transcript, episode=episode))


def public_webvtt_content(content: str, transcript: Transcript, *, episode: Any | None = None) -> str:
    """Return WebVTT ``content`` with approved names and without labels that are not public."""
    content = apply_public_speaker_mapping_to_webvtt_content(content, transcript, episode=episode)
    return webvtt.sanitize_webvtt_content(
        content, strict_public_speaker_labels_for_transcript(transcript, episode=episode)
    )


def public_podlove_data_for_audio(audio: Audio, *, episode: Any | None = None) -> dict[str, Any]:
    """Return the public Podlove data a player shows for ``audio``.

    Players work without a transcript, so a missing or unusable one is an
    empty dict rather than an error. A storage that fails is an error: the
    transcript is there, and the next request may get it.
    """
    if not hasattr(audio, "transcript"):
        return {}
    transcript = audio.transcript
    if not transcript.podlove:
        return {}
    try:
        data = read_json_object(transcript.podlove)
    except OSError as exc:
        if is_storage_failure(exc):
            raise
        return {}
    except (ValueError, parsing.TranscriptArtifactError):
        return {}
    return public_podlove_data(data, transcript, episode=episode)
