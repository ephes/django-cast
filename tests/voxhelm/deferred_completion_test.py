"""On a worker backend the completion task looks at the job and comes back, instead of waiting for it."""

import base64
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from cast.devdata import create_transcript
from cast.models import TranscriptGeneration
from cast.transcripts.versions import read_previous
from cast.voxhelm import VoxhelmClient, VoxhelmConnectionError, VoxhelmTranscriptService
from cast.voxhelm_tasks import CHECK_AGAIN_AFTER, complete_transcript_generation
from tests.voxhelm.tasks_status_helpers import (
    VALID_DOTE_ARTIFACT,
    VALID_PODLOVE_ARTIFACT,
    VALID_VTT_ARTIFACT,
    end_attempt,
)

pytestmark = pytest.mark.django_db
Status = TranscriptGeneration.Status


@pytest.fixture
def generation(audio, settings):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    settings.TASKS = {
        **settings.TASKS,
        "cast_transcripts": {
            "BACKEND": "django_tasks.backends.dummy.DummyBackend",
            "ENQUEUE_ON_COMMIT": False,  # django-tasks 0.7 waits for the commit otherwise
        },
    }
    return TranscriptGeneration.objects.create(
        audio=audio, status=Status.QUEUED, task_ref="ref", voxhelm_job_id="job-1", source_url="https://example.com/a"
    )


@pytest.fixture
def polls(monkeypatch):
    """Answers of the service, one per look at the job."""
    answers = []

    def get_job(self, job_id):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"id": job_id, "state": answer}

    monkeypatch.setattr(VoxhelmClient, "get_job", get_job)
    return answers


@pytest.fixture
def imported(monkeypatch):
    payloads = []

    def complete_audio_job(self, audio, **kwargs):
        payloads.append(kwargs["initial_job_payload"])
        end_attempt(kwargs["generation_id"])

    monkeypatch.setattr(VoxhelmTranscriptService, "complete_audio_job", complete_audio_job)
    return payloads


def queued():
    return complete_transcript_generation.get_backend().results


def run(generation):
    complete_transcript_generation.func(generation.pk, attempt_id=str(generation.attempt_id))
    generation.refresh_from_db()


def test_the_worker_is_free_while_the_job_runs(generation, polls, imported):
    polls += ["running", VoxhelmConnectionError("offline"), "succeeded"]

    run(generation)
    assert generation.status == Status.RUNNING
    [again] = queued()
    assert again.args == [generation.pk, None]
    assert again.kwargs == {"attempt_id": str(generation.attempt_id), "using": "default"}
    assert timedelta(0) < again.task.run_after - timezone.now() <= CHECK_AGAIN_AFTER

    run(generation)
    assert (generation.status, len(queued()), imported) == (Status.RUNNING, 2, [])

    run(generation)
    assert generation.status == Status.SUCCEEDED
    assert imported == [{"id": "job-1", "state": "succeeded"}]
    assert len(queued()) == 3

    run(generation)
    assert len(queued()) == 3, "the run after the last one does nothing"


def test_a_worker_that_dies_has_queued_the_next_run(generation, polls, imported, monkeypatch):
    class Killed(BaseException):
        pass

    with monkeypatch.context() as patch:
        patch.setattr(VoxhelmClient, "look_at_job", lambda *args: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            run(generation)
    assert len(queued()) == 1

    polls.append("succeeded")
    run(generation)
    assert generation.status == Status.SUCCEEDED


def test_a_job_that_never_ends_fails_after_the_poll_timeout(generation, polls, imported, settings):
    settings.CAST_VOXHELM_POLL_TIMEOUT = 60
    polls += ["running", "running"]
    run(generation)
    TranscriptGeneration.objects.update(started_at=timezone.now() - timedelta(seconds=61))
    with pytest.raises(Exception, match="Timed out waiting for Voxhelm job job-1"):
        run(generation)
    generation.refresh_from_db()
    assert generation.status == Status.FAILED
    assert "Timed out" in generation.error_message


def test_a_replaced_attempt_queues_nothing(generation, polls):
    TranscriptGeneration.objects.update(status=Status.FAILED)
    run(generation)
    assert queued() == []


def test_a_worker_that_dies_after_the_import_keeps_the_previous_version(
    generation, monkeypatch, django_capture_on_commit_callbacks
):
    class Killed(BaseException):
        pass

    artifacts = {"podlove": VALID_PODLOVE_ARTIFACT, "dote": VALID_DOTE_ARTIFACT, "vtt": VALID_VTT_ARTIFACT}
    job = {"id": "job-1", "state": "succeeded", "result": {"artifacts": {name: name for name in artifacts}}}
    monkeypatch.setattr(VoxhelmClient, "get_job", lambda self, job_id: job)
    monkeypatch.setattr(VoxhelmClient, "download_artifact", lambda self, path: artifacts[path])
    transcript = create_transcript(
        audio=generation.audio, podlove={"transcripts": [{"start_ms": 0, "text": "corrected by hand"}]}
    )
    complete = VoxhelmTranscriptService.complete_audio_job

    def complete_and_die(self, *args, **kwargs):
        complete(self, *args, **kwargs)
        raise Killed

    with monkeypatch.context() as patch, django_capture_on_commit_callbacks(execute=True):
        patch.setattr(VoxhelmTranscriptService, "complete_audio_job", complete_and_die)
        with pytest.raises(Killed):
            run(generation)
    generation.refresh_from_db()
    assert (generation.status, generation.completed_at is None) == (Status.SUCCEEDED, False)

    with django_capture_on_commit_callbacks(execute=True):
        run(generation)  # the run that was queued before the import

    transcript.refresh_from_db()
    previous = json.loads(base64.b64decode(read_previous(transcript)["files"]["podlove"]["content"]))
    assert previous["transcripts"][0]["text"] == "corrected by hand"
