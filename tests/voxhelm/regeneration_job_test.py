"""Replacing a transcript needs a new Voxhelm job, a retry the job that may still be running."""

import json

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import TestCase

from cast.models import Audio, Transcript, TranscriptGeneration
from cast.transcripts.regeneration import sign_regeneration
from cast.voxhelm import VoxhelmError, build_audio_task_ref, enqueue_audio_transcript_generation
from tests.transcripts.corrections_helpers import dote_data, podlove_data, vtt_content

pytestmark = pytest.mark.django_db


class FakeVoxhelm:
    """Return the existing job for a repeated request, like Voxhelm does for one ``task_ref``."""

    diarization_enabled = False
    known_speaker_enabled = False

    def __init__(self):
        self.jobs = {}
        self.text = "first model"
        self.submit_error = None
        self.wait_error = None
        self.on_submit = None

    def submit_transcription_job(self, *, source_url, task_ref, **kwargs):
        job_id = task_ref
        self.jobs.setdefault(job_id, {"id": job_id, "state": "running", "text": self.text})
        if self.on_submit:
            on_submit, self.on_submit = self.on_submit, None
            on_submit()
        if self.submit_error:
            raise VoxhelmError(self.submit_error)
        return self.jobs[job_id]

    def wait_for_job(self, job_id):
        if self.wait_error:
            raise VoxhelmError(self.wait_error)
        artifacts = {kind: f"{job_id}/{kind}" for kind in ("podlove", "dote", "vtt")}
        return {"id": job_id, "state": "succeeded", "result": {"artifacts": artifacts}}

    def download_artifact(self, path):
        job_id, kind = path.split("/")
        texts = [(10000, self.jobs[job_id]["text"])]
        if kind == "vtt":
            return vtt_content(texts).encode()
        return json.dumps(podlove_data(texts) if kind == "podlove" else dote_data(texts)).encode()


@pytest.fixture
def voxhelm(settings, mocker):
    settings.MEDIA_URL = "https://media.example.com/"
    fake = FakeVoxhelm()
    mocker.patch("cast.voxhelm.service.VoxhelmClient.from_settings", return_value=fake)
    return fake


def generate(audio, **kwargs):
    # A new request loads the audio again, so no cached generation is reused.
    with TestCase.captureOnCommitCallbacks(execute=True):
        enqueue_audio_transcript_generation(audio=Audio.objects.get(pk=audio.pk), **kwargs)
    return TranscriptGeneration.objects.get(audio=audio)


def transcript_text(audio):
    return Transcript.objects.get(audio=audio).podlove_data["transcripts"][0]["text"]


def test_generating_again_after_success_transcribes_again(voxhelm, audio):
    first = generate(audio)
    assert (first.status, first.task_ref) == ("succeeded", build_audio_task_ref(audio.pk))
    assert transcript_text(audio) == "first model"

    voxhelm.text = "better model"
    second = generate(audio)

    assert second.status == "succeeded"
    assert second.voxhelm_job_id != first.voxhelm_job_id
    assert transcript_text(audio) == "better model"


@pytest.mark.parametrize("failure", ["submit_error", "wait_error"])
def test_retry_after_failed_replacement_asks_for_the_same_job(voxhelm, audio, failure):
    generate(audio)
    voxhelm.text = "better model"
    setattr(voxhelm, failure, "timed out")
    try:
        failed = generate(audio)
    except VoxhelmError:
        failed = TranscriptGeneration.objects.get(audio=audio)
    assert failed.status == "failed"
    assert transcript_text(audio) == "first model"
    assert failed.voxhelm_job_id == ("" if failure == "submit_error" else failed.task_ref)

    setattr(voxhelm, failure, None)
    retried = generate(audio)

    assert (retried.status, retried.task_ref) == ("succeeded", failed.task_ref)
    assert len(voxhelm.jobs) == 2
    assert transcript_text(audio) == "better model"


@pytest.mark.parametrize("confirmed", [True, False])
def test_overlapping_replacements_ask_for_one_job(voxhelm, audio, confirmed):
    generate(audio)
    voxhelm.text = "better model"
    voxhelm.on_submit = lambda: enqueue_audio_transcript_generation(audio=Audio.objects.get(pk=audio.pk))
    stored = Audio.objects.get(pk=audio.pk)
    # The admin sends a token of the reviewed state, the editor API does not.
    token = sign_regeneration(stored, stored.transcript) if confirmed else None

    generate(audio, regeneration_token=token)

    assert len(voxhelm.jobs) == 2
    assert transcript_text(audio) == "better model"


def test_failed_submission_keeps_an_overlapping_one(voxhelm, audio):
    generate(audio)
    voxhelm.text = "better model"

    def overlap():
        enqueue_audio_transcript_generation(audio=Audio.objects.get(pk=audio.pk))
        voxhelm.submit_error = "timed out"

    voxhelm.on_submit = overlap
    with TestCase.captureOnCommitCallbacks(execute=True), pytest.raises(VoxhelmError):
        enqueue_audio_transcript_generation(audio=Audio.objects.get(pk=audio.pk))

    generation = TranscriptGeneration.objects.get(audio=audio)
    assert (generation.status, generation.voxhelm_job_id) == ("succeeded", generation.task_ref)
    assert transcript_text(audio) == "better model"


@pytest.mark.parametrize("with_generation_row", [True, False])
def test_retry_after_rolled_back_replacement_asks_for_the_same_job(voxhelm, audio, with_generation_row):
    generate(audio)
    if not with_generation_row:
        TranscriptGeneration.objects.all().delete()
    voxhelm.text = "better model"
    voxhelm.submit_error = "timed out"
    # ATOMIC_REQUESTS rolls the failed generation back together with the request.
    with pytest.raises(VoxhelmError), transaction.atomic():
        generate(audio)

    voxhelm.submit_error = None
    generate(audio)

    assert len(voxhelm.jobs) == 2
    assert transcript_text(audio) == "better model"


def test_retry_after_failed_first_generation_keeps_the_job(voxhelm, audio):
    voxhelm.wait_error = "timed out"
    failed = generate(audio)
    assert failed.status == "failed"

    voxhelm.wait_error = None
    retried = generate(audio)

    assert (retried.status, retried.task_ref) == ("succeeded", failed.task_ref)
    assert len(voxhelm.jobs) == 1


def test_existing_transcript_without_generation_row_is_transcribed_again(voxhelm, audio):
    generate(audio)
    TranscriptGeneration.objects.all().delete()
    voxhelm.text = "better model"

    generate(audio)

    assert transcript_text(audio) == "better model"


def replace_recording(audio, name):
    audio = Audio.objects.get(pk=audio.pk)
    audio.m4a = ContentFile(b"another recording", name=name)
    audio.save(duration=False, cache_file_sizes=False)


def test_a_file_replaced_during_the_submission_does_not_get_the_old_words(voxhelm, audio):
    voxhelm.on_submit = lambda: replace_recording(audio, "new.m4a")
    with pytest.raises(VoxhelmError, match="The audio file was replaced"):
        generate(audio)
    assert TranscriptGeneration.objects.get(audio=audio).status == "failed"
    assert not Transcript.objects.exists()

    voxhelm.text = "new recording"
    assert generate(audio).status == "succeeded"
    assert transcript_text(audio) == "new recording"


@pytest.mark.parametrize("command", [False, True])
def test_a_file_overwritten_under_its_name_gets_its_own_job(voxhelm, audio, monkeypatch, command):
    voxhelm.wait_error = "Timed out"
    if command:
        with pytest.raises(CommandError):
            call_command("generate_transcripts", audio_id=[audio.pk])
    else:
        assert generate(audio).status == "failed"
    name = Audio.objects.get(pk=audio.pk).m4a.name
    monkeypatch.setattr(FileSystemStorage, "save", lambda self, *args, **kwargs: name)
    replace_recording(audio, "same.m4a")
    monkeypatch.undo()
    assert Audio.objects.get(pk=audio.pk).m4a.name == name

    voxhelm.wait_error, voxhelm.text = None, "new recording"
    if command:
        call_command("generate_transcripts", audio_id=[audio.pk])
    else:
        assert generate(audio).status == "succeeded"
    assert transcript_text(audio) == "new recording"
