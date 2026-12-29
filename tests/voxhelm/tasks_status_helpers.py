"""Shared test data and setup helpers."""

from cast.models import TranscriptGeneration

VALID_PODLOVE_ARTIFACT = b'{"transcripts": [{"text": "done"}]}'


VALID_DOTE_ARTIFACT = (
    b'{"lines": [{"startTime": "00:00:00,000", "endTime": "00:00:00,100", "speakerDesignation": "", "text": "done"}]}'
)


VALID_VTT_ARTIFACT = b"WEBVTT\n\n00:00:00.000 --> 00:00:00.100\ndone\n"


def end_attempt(generation_id: int) -> None:
    """End an attempt like the import of its transcript, for tests that replace the import."""
    TranscriptGeneration.objects.filter(pk=generation_id).update(status=TranscriptGeneration.Status.SUCCEEDED)
