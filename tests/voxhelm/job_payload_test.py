"""Without the settings for uploads and priority, Voxhelm gets the same requests as before they existed."""

import io
import json

import pytest

from cast.models import Contributor, EpisodeContributor
from cast.models.contributors import ContributorVoiceReference
from cast.voxhelm import VoxhelmTranscriptService

pytestmark = pytest.mark.django_db


@pytest.fixture
def requests(settings, monkeypatch):
    settings.MEDIA_URL = "https://media.example.com/"
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    sent = []

    def open_url(request, *, timeout, follow_redirects=True):
        sent.append((request.get_method(), request.full_url, dict(request.header_items()), request.data, timeout))
        return io.BytesIO(b'{"id": "job-1", "state": "queued"}')

    monkeypatch.setattr("cast.voxhelm.client.open_url", open_url)
    return sent


def expected_request(audio, **changes):
    payload = {
        "job_type": "transcribe",
        "priority": "normal",
        "lane": "batch",
        "backend": "auto",
        "model": "auto",
        "input": {"kind": "url", "url": f"https://media.example.com/{audio.m4a.name}"},
        "output": {"formats": ["podlove", "dote", "vtt"]},
        "context": {"consumer": "django-cast", "audio_id": audio.pk},
        "task_ref": f"cast-audio-{audio.pk}",
        **changes,
    }
    headers = {"Authorization": "Bearer secret", "Content-type": "application/json"}
    return ("POST", "https://voxhelm.example/v1/jobs", headers, json.dumps(payload).encode(), 30.0)


def test_plain_transcription_sends_the_same_request_as_ever(requests, audio):
    VoxhelmTranscriptService().submit_for_audio(audio)

    assert requests == [expected_request(audio)]


def test_known_speakers_send_the_same_request_as_ever(requests, settings, episode):
    settings.CAST_VOXHELM_DIARIZATION_ENABLED = True
    settings.CAST_VOXHELM_KNOWN_SPEAKER_ENABLED = True
    settings.CAST_VOXHELM_LANGUAGE = "de"
    audio = episode.podcast_audio
    for name in ("Anna", "Ben"):
        contributor = Contributor.objects.create(display_name=name, slug=name.lower())
        EpisodeContributor.objects.create(episode=episode, contributor=contributor)
    ContributorVoiceReference.objects.create(
        contributor=contributor,
        source_audio=audio,
        start_seconds=1,
        end_seconds=2,
        status=ContributorVoiceReference.Status.APPROVED,
        consent_confirmed=True,
    )

    VoxhelmTranscriptService().submit_for_audio(audio)

    url = {"kind": "url", "url": f"https://media.example.com/{audio.m4a.name}"}
    reference = {"kind": "source_range", "audio": url, "start": 1.0, "end": 2.0}
    known_speakers = [{"id": str(contributor.pk), "name": "Ben", "references": [reference]}]
    assert requests == [
        expected_request(
            audio,
            task_ref=f"cast-audio-{audio.pk}-diarized-2-speakers",
            language="de",
            diarization={
                "enabled": True,
                "strategy": "pyannote_known_speaker",
                "known_speakers": known_speakers,
            },
        )
    ]
