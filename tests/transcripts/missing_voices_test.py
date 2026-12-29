"""Voxhelm names the speakers in the Podlove and DOTe files, but not in the WebVTT file."""

import json

import pytest

from cast.transcripts.webvtt import add_missing_voices
from cast.voxhelm import VoxhelmTranscriptService

pytestmark = pytest.mark.django_db

CUES = """WEBVTT

00:00:00.500 --> 00:00:01.000
Hello &amp; welcome

00:00:01.000 --> 00:00:02.000
Thanks

00:00:02.000 --> 00:00:03.000
(music)
"""
SEGMENTS = [
    {"start_ms": 500, "speaker": "SPEAKER_00", "text": "Hello & welcome"},
    {"start": "00:00:01.000", "speaker": "SPEAKER_01", "text": "Thanks"},
    {"start_ms": 2000, "speaker": "", "text": "(music)"},
]


def test_cues_get_the_speaker_of_their_segment():
    named = add_missing_voices(CUES, {"transcripts": SEGMENTS})
    assert named == CUES.replace("Hello", "<v SPEAKER_00>Hello").replace("Thanks", "<v SPEAKER_01>Thanks")
    assert add_missing_voices(named, {"transcripts": [{"start_ms": 500, "speaker": "SPEAKER_07"}]}) == named


def test_a_cue_with_two_possible_speakers_gets_none():
    segments = [{"start_ms": 500, "speaker": name} for name in ("SPEAKER_00", "SPEAKER_01", "SPEAKER_00")]
    assert add_missing_voices(CUES, {"transcripts": segments}) == CUES


@pytest.mark.parametrize("data", [{}, {"transcripts": {}}, {"transcripts": [None, {"speaker": "A"}]}])
def test_other_podlove_files_change_nothing(data):
    assert add_missing_voices(CUES, data) == CUES


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_an_import_names_the_voices_in_all_files(audio, bom):
    line = {"startTime": "00:00:00,500", "endTime": "00:00:01,000", "speakerDesignation": "SPEAKER_00", "text": "Hi"}

    def imported(segments):
        transcript, _created = VoxhelmTranscriptService._get_or_create_transcript(audio=audio)
        VoxhelmTranscriptService._save_artifacts(
            transcript=transcript,
            audio=audio,
            podlove=json.dumps({"transcripts": segments}).encode(),
            dote=json.dumps({"lines": [line]}).encode(),
            vtt=bom + CUES.encode(),
        )
        with transcript.vtt.open("rb") as file:
            return transcript, file.read()

    transcript, content = imported(SEGMENTS)
    assert b"<v SPEAKER_00>Hello &amp; welcome" in content
    # Giving the voice a name reaches this file too now.
    assert transcript.rewrite_speaker_labels({"SPEAKER_00": "Eva"})
    with transcript.vtt.open("rb") as file:
        assert b"<v Eva>Hello &amp; welcome" in file.read()
    # Without speakers the file stays exactly as Voxhelm sent it.
    assert imported([])[1] == bom + CUES.encode()
