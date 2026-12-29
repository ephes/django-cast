"""Transcript generation status helpers with leaf-model imports only.

This module is imported during ``cast.models`` package initialisation (via
``models/pages`` → ``wagtail_panels``), so it must only import model LEAF
submodules, never the ``cast.models`` package or ``cast.voxhelm``.
"""

from __future__ import annotations

from json import JSONDecodeError
from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy

from cast.models.transcript_generation import TranscriptGeneration

if TYPE_CHECKING:
    from cast.models.audio import Audio
    from cast.models.transcript import Transcript


# The codes of Voxhelm that editors can act on. Voxhelm may send others.
DIARIZATION_WARNINGS = {
    "speaker_count_mismatch": gettext_lazy(
        "The number of voices in the recording does not match the number of contributors of the episode."
    ),
    "imbalanced_speaker_clusters": gettext_lazy(
        "One voice speaks hardly at all. It is often noise or a part of another voice, "
        "while two people may share one label."
    ),
}


def transcript_complete(transcript: Transcript) -> bool:
    if not (transcript.podlove and transcript.vtt and transcript.dote):
        return False
    try:
        podlove_data = transcript.podlove_data
        dote_data = transcript.dote_data
    except JSONDecodeError:
        return False
    if not isinstance(podlove_data, dict) or not isinstance(dote_data, dict):
        return False
    return bool(podlove_data.get("transcripts")) and bool(dote_data.get("lines"))


def get_transcript_generation(audio: Audio) -> TranscriptGeneration | None:
    try:
        return audio.transcript_generation
    except TranscriptGeneration.DoesNotExist:
        return None


def get_transcript_generation_status_context(*, audio: Audio) -> dict[str, str | bool]:
    generation = get_transcript_generation(audio)
    if generation is None:
        return {
            "transcript_generation_active": False,
            "transcript_generation_status": "",
            "transcript_generation_message": "",
            "transcript_generation_error": "",
            "transcript_generation_transcript_url": "",
        }

    message_lookup = {
        TranscriptGeneration.Status.QUEUED.value: _("Transcript generation is queued."),
        TranscriptGeneration.Status.RUNNING.value: _("Transcript generation is running."),
        TranscriptGeneration.Status.SUCCEEDED.value: _("Transcript generation completed."),
        TranscriptGeneration.Status.FAILED.value: _("Transcript generation failed."),
    }
    if generation.is_stale:
        return {
            "transcript_generation_active": False,
            "transcript_generation_status": _("Interrupted"),
            "transcript_generation_message": _(
                "Transcript generation was interrupted. Generate the transcript again."
            ),
            "transcript_generation_error": generation.error_message,
            "transcript_generation_transcript_url": "",
        }
    transcript_url = ""
    if generation.status == TranscriptGeneration.Status.SUCCEEDED and hasattr(audio, "transcript"):
        transcript_url = reverse("cast-transcript:edit", args=(audio.transcript.pk,))
    return {
        "transcript_generation_active": generation.is_active,
        "transcript_generation_status": generation.get_status_display(),
        "transcript_generation_message": message_lookup[generation.status],
        "transcript_generation_error": generation.error_message,
        "transcript_generation_transcript_url": transcript_url,
    }


def get_diarization_warnings(transcript: Transcript) -> list[str]:
    """Return what Voxhelm doubts about the voices of this transcript.

    The warnings belong to the files of one run: they do not show for uploaded files
    or a restored version.
    """
    generation = get_transcript_generation(transcript.audio)
    quality = generation.diarization_quality if generation is not None else None
    if not quality or quality["source_fingerprint"] != transcript.source_fingerprint:
        return []
    return [str(text) for code, text in DIARIZATION_WARNINGS.items() if code in quality["warnings"]]


def transcript_voice_counts(transcript: Transcript) -> dict[str, int]:
    """Count materialized label mappings without opening artifacts in list/panel requests.

    Import and file saves synchronize these rows. A stale approval never counts
    as named. Public rendering still checks episode visibility separately.
    """
    rows = [row for row in transcript.speaker_mappings.all() if row.active]
    return {
        "named": sum(row.is_current_for_fingerprint(transcript.source_fingerprint) for row in rows),
        "total": len(rows),
    }
