"""Voxhelm's doubts about the voices of a transcript reach the editor."""

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse

from cast.models import Transcript, TranscriptGeneration
from cast.transcripts.versions import restore
from cast.voxhelm import VoxhelmTranscriptService
from cast.voxhelm.service import diarization_warnings
from tests.voxhelm.regeneration_job_test import FakeVoxhelm, generate

pytestmark = pytest.mark.django_db

MIXED_UP = "Some speakers may be mixed up."
MISMATCH = "The number of voices in the recording does not match"
IMBALANCED = "One voice speaks hardly at all."


def job(warnings):
    return {"result": {"metadata": {"diarization": {"quality": {"warnings": warnings}}}}}


class ReportingVoxhelm(FakeVoxhelm):
    metadata = None

    def wait_for_job(self, job_id):
        payload = super().wait_for_job(job_id)
        if self.metadata is not None:
            payload["result"]["metadata"] = self.metadata
        return payload


@pytest.fixture
def voxhelm(settings, mocker):
    settings.MEDIA_URL = "https://media.example.com/"
    fake = ReportingVoxhelm()
    mocker.patch("cast.voxhelm.service.VoxhelmClient.from_settings", return_value=fake)
    return fake


@pytest.fixture
def edit_page(admin_client, audio):
    def content():
        response = admin_client.get(reverse("cast-transcript:edit", args=(Transcript.objects.get(audio=audio).pk,)))
        assert response.status_code == 200
        return response.content.decode()

    return content


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"result": None},
        {"result": {"metadata": []}},
        {"result": {"metadata": {"diarization": {"enabled": True}}}},
        job(None),
        job("speaker_count_mismatch"),
        job([]),
        job(["from_the_future", None, {"code": 1}]),
    ],
)
def test_missing_and_unknown_warnings_are_no_error(payload):
    assert diarization_warnings(payload) == []


def test_known_warnings_are_kept_next_to_unknown_ones():
    payload = job(["from_the_future", "imbalanced_speaker_clusters", "speaker_count_mismatch"])
    assert diarization_warnings(payload) == ["speaker_count_mismatch", "imbalanced_speaker_clusters"]


def test_transcript_page_shows_warnings_until_a_run_without_them(voxhelm, audio, edit_page):
    voxhelm.metadata = job(["speaker_count_mismatch"])["result"]["metadata"]
    generate(audio)
    content = edit_page()
    assert MIXED_UP in content
    assert MISMATCH in content
    assert IMBALANCED not in content

    voxhelm.metadata = None
    voxhelm.text = "better model"
    generate(audio)
    assert MIXED_UP not in edit_page()


def test_warnings_belong_to_the_files_of_the_run(voxhelm, audio, edit_page):
    generate(audio)
    assert MIXED_UP not in edit_page()
    voxhelm.metadata = job(["imbalanced_speaker_clusters"])["result"]["metadata"]
    voxhelm.text = "better model"
    generate(audio)
    assert IMBALANCED in edit_page()

    restore(Transcript.objects.get(audio=audio))
    assert MIXED_UP not in edit_page()
    restore(Transcript.objects.get(audio=audio))
    assert IMBALANCED in edit_page()

    transcript = Transcript.objects.get(audio=audio)
    transcript.vtt.save("own.vtt", ContentFile(b"WEBVTT\n\n00:00.000 --> 00:01.000\nown\n"))
    assert MIXED_UP not in edit_page()


def test_transcript_without_generation_shows_no_warnings(voxhelm, audio, edit_page):
    generate(audio)
    TranscriptGeneration.objects.all().delete()
    assert MIXED_UP not in edit_page()


def test_synchronous_generation_stores_warnings(voxhelm, audio, edit_page):
    voxhelm.metadata = job(["speaker_count_mismatch"])["result"]["metadata"]
    VoxhelmTranscriptService(client=voxhelm).generate_for_audio(audio)
    assert MISMATCH in edit_page()
