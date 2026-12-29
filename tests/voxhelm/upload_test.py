"""With ``CAST_VOXHELM_UPLOAD_AUDIO`` Voxhelm gets the audio file itself instead of its URL."""

import hashlib
import io
import socket
import threading
import tracemalloc
from datetime import timedelta
from ssl import SSLEOFError
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import Request

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from cast.api.editor.transcripts import configuration_payload
from cast.models import Audio, Contributor, EpisodeContributor, Transcript, TranscriptGeneration, VoxhelmSettings
from cast.models.contributors import ContributorVoiceReference
from cast.safe_fetch import open_upload
from cast.views.voxhelm import get_generation_readiness
from cast.voxhelm import (
    VoxhelmClient,
    VoxhelmConnectionError,
    VoxhelmError,
    VoxhelmTranscriptService,
    enqueue_audio_transcript_generation,
)
from cast.voxhelm.uploads import AudioUpload
from cast.voxhelm_tasks import complete_transcript_generation

from .fake_voxhelm import TOKEN, FakeVoxhelm

pytestmark = pytest.mark.django_db
Status = TranscriptGeneration.Status


@pytest.fixture
def voxhelm(settings):
    fake = FakeVoxhelm()
    settings.CAST_VOXHELM_API_BASE = fake.url
    settings.CAST_VOXHELM_API_KEY = TOKEN
    settings.CAST_VOXHELM_UPLOAD_AUDIO = True
    settings.TASKS = {
        **settings.TASKS,
        "cast_transcripts": {"BACKEND": "django_tasks.backends.dummy.DummyBackend", "ENQUEUE_ON_COMMIT": False},
    }
    yield fake
    fake.close()


@pytest.fixture
def generate(django_capture_on_commit_callbacks):
    """Request a transcript and run the worker once."""

    def generate(audio, **kwargs):
        audio = Audio.objects.get(pk=audio.pk)
        with django_capture_on_commit_callbacks(execute=True):
            result = enqueue_audio_transcript_generation(audio=audio, **kwargs)
        assert result.enqueued
        return work(result.generation, episode=kwargs.get("episode"))

    return generate


def work(generation, *, episode=None):
    try:
        complete_transcript_generation.func(
            generation.pk, episode.pk if episode is not None else None, attempt_id=str(generation.attempt_id)
        )
    except VoxhelmError:
        pass  # The worker logs it; the generation has the message.
    generation.refresh_from_db()
    return generation


def test_the_worker_uploads_the_audio_and_imports_the_transcript(
    voxhelm, audio, settings, django_capture_on_commit_callbacks
):
    settings.CAST_VOXHELM_PRIORITY = "low"
    with django_capture_on_commit_callbacks(execute=True):
        generation = enqueue_audio_transcript_generation(audio=audio).generation
    assert voxhelm.requests == [], "the request of the editor does not wait for the upload"
    assert (generation.status, generation.voxhelm_job_id) == (Status.QUEUED, "")

    work(generation)

    [upload], [job] = voxhelm.uploads.values(), voxhelm.jobs
    with default_storage.open(audio.m4a.name) as file:
        assert upload["sha256"] == hashlib.sha256(file.read()).hexdigest()
    assert (upload["filename"], upload["content_type"]) == (f"audio-{audio.pk}.m4a", "audio/mp4")
    assert job["payload"] == {
        "job_type": "transcribe",
        "priority": "low",
        "lane": "batch",
        "backend": "auto",
        "model": "auto",
        "input": {"kind": "upload", "upload_id": upload["id"]},
        "output": {"formats": ["podlove", "dote", "vtt"]},
        "context": {"consumer": "django-cast", "audio_id": audio.pk},
        "task_ref": f"cast-audio-{audio.pk}",
    }
    assert (generation.status, generation.voxhelm_job_id) == (Status.RUNNING, "job-1")
    # The first task and the next look at the job, which runs in the meantime.
    assert len(complete_transcript_generation.get_backend().results) == 2

    voxhelm.succeed()
    work(generation)

    assert (generation.status, generation.error_message) == (Status.SUCCEEDED, "")
    assert Transcript.objects.get(audio=audio).podlove_data == {"transcripts": [{"text": "done"}]}
    assert voxhelm.requests.count("POST /v1/uploads") == voxhelm.requests.count("POST /v1/jobs") == 1


def test_a_retry_after_a_lost_answer_finds_the_job(voxhelm, audio, generate):
    voxhelm.lose_answer_to = "/v1/jobs"
    assert generate(audio).status == Status.FAILED

    generation = generate(audio)

    assert (generation.status, generation.voxhelm_job_id) == (Status.RUNNING, "job-1")
    assert (len(voxhelm.jobs), voxhelm.requests.count("POST /v1/uploads")) == (1, 1)


def test_an_interrupted_worker_leaves_the_upload_for_the_next_one(voxhelm, audio, generate, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(VoxhelmClient, "submit_transcription_job", killed)
        generate(audio)
    TranscriptGeneration.objects.update(started_at=timezone.now() - timedelta(days=1))

    generation = generate(audio)

    assert (generation.status, generation.voxhelm_job_id) == (Status.RUNNING, "job-1")
    assert (len(voxhelm.jobs), voxhelm.requests.count("POST /v1/uploads")) == (1, 1)


def test_a_retry_after_a_lost_upload_uploads_again(voxhelm, audio, generate):
    voxhelm.lose_answer_to = "/v1/uploads"
    generation = generate(audio)
    assert generation.status == Status.FAILED
    assert "could not be uploaded to Voxhelm" in generation.error_message
    assert voxhelm.jobs == []

    assert generate(audio).status == Status.RUNNING
    assert len(voxhelm.jobs) == 1


@pytest.mark.parametrize("remote_worker, uploads", [(True, 1), (False, 2)])
def test_a_retry_after_a_failed_job_submits_a_new_one(voxhelm, audio, generate, remote_worker, uploads):
    generation = generate(audio)
    voxhelm.fail(remote_worker=remote_worker)
    assert work(generation).error_message == "The worker failed."

    assert generate(audio).voxhelm_job_id == "job-2"
    assert voxhelm.requests.count("POST /v1/uploads") == uploads


def test_an_expired_upload_is_sent_again(voxhelm, audio, generate, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(VoxhelmClient, "submit_transcription_job", lambda self, **kwargs: {"state": "failed"})
        assert generate(audio).status == Status.FAILED
    for upload in voxhelm.uploads.values():
        upload["expired"] = True

    assert generate(audio).voxhelm_job_id == "job-1"
    assert len(voxhelm.uploads) == 2


def test_another_refusal_of_a_retry_uploads_nothing(voxhelm, audio, generate, monkeypatch):
    voxhelm.lose_answer_to = "/v1/jobs"
    generate(audio)
    monkeypatch.setattr(voxhelm, "submit", lambda payload: (503, {"error": {"message": "Server is busy."}}))

    generation = generate(audio)

    assert (generation.status, "Server is busy." in generation.error_message) == (Status.FAILED, True)
    assert voxhelm.requests.count("POST /v1/uploads") == 1


def test_a_replaced_file_is_uploaded(voxhelm, audio, generate):
    voxhelm.lose_answer_to = "/v1/jobs"
    generate(audio)
    audio.mp3.save("new.mp3", ContentFile(b"another recording"), save=False)
    Audio.objects.filter(pk=audio.pk).update(mp3=audio.mp3.name)

    assert generate(audio).voxhelm_job_id == "job-2"
    *_, upload = voxhelm.uploads.values()
    assert (upload["filename"], upload["size_bytes"]) == (f"audio-{audio.pk}.mp3", len(b"another recording"))
    audio.mp3.delete(save=False)


def replace_recording(audio, name="new.m4a"):
    audio = Audio.objects.get(pk=audio.pk)
    audio.m4a = ContentFile(b"another recording", name=name)
    audio.save(duration=False, cache_file_sizes=False)


def test_a_file_replaced_before_the_worker_starts_ends_the_transcription(
    voxhelm, audio, generate, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        generation = enqueue_audio_transcript_generation(audio=audio).generation
    attempt = generation.attempt_id
    replace_recording(audio)

    work(generation)

    assert (generation.status, voxhelm.requests) == (Status.FAILED, [])
    assert "The audio file was replaced" in generation.error_message
    assert generation.attempt_id != attempt  # a late answer about it finds nothing to bring back
    assert generate(audio).voxhelm_job_id == "job-1"


def test_a_file_replaced_during_the_transcription_does_not_get_the_old_words(voxhelm, audio, generate):
    generation = generate(audio)
    voxhelm.succeed()
    replace_recording(audio)

    work(generation)

    assert generation.status == Status.FAILED
    assert not Transcript.objects.filter(audio=audio).exists()
    assert generate(audio).voxhelm_job_id == "job-2"


def test_a_file_replaced_while_the_command_waits_does_not_get_the_old_words(voxhelm, audio, monkeypatch):
    original = VoxhelmClient.wait_for_job

    def replaced(self, job_id):
        voxhelm.succeed()
        replace_recording(audio)
        return original(self, job_id)

    monkeypatch.setattr(VoxhelmClient, "wait_for_job", replaced)
    with pytest.raises(VoxhelmError):
        VoxhelmTranscriptService().generate_for_audio(audio)

    assert TranscriptGeneration.objects.get(audio=audio).status == Status.FAILED
    assert not Transcript.objects.filter(audio=audio).exists()


@pytest.mark.parametrize("change", ["title", "another format"])
def test_the_transcription_goes_on_if_its_file_stays(voxhelm, audio, generate, change):
    generation = generate(audio)
    voxhelm.succeed()
    changed = Audio.objects.get(pk=audio.pk)
    if change == "title":
        changed.title = "changed"
    else:
        changed.opus = ContentFile(b"the same recording", name="new.opus")
    changed.save(duration=False, cache_file_sizes=False)

    assert work(generation).status == Status.SUCCEEDED


def test_generating_again_transcribes_again(voxhelm, audio, generate):
    generation = generate(audio)
    voxhelm.succeed()
    assert work(generation).status == Status.SUCCEEDED

    assert generate(audio).voxhelm_job_id == "job-2"


def test_a_replaced_attempt_submits_no_job(voxhelm, audio, generate, monkeypatch):
    original = VoxhelmClient.stage_upload

    def replaced(self, *args, **kwargs):
        upload_id = original(self, *args, **kwargs)
        TranscriptGeneration.objects.update(status=Status.QUEUED)
        return upload_id

    monkeypatch.setattr(VoxhelmClient, "stage_upload", replaced)

    generation = generate(audio)

    assert (generation.status, generation.voxhelm_upload, voxhelm.jobs) == (Status.QUEUED, None, [])


def test_an_attempt_replaced_during_the_submission_stops(voxhelm, audio, generate, monkeypatch):
    original = VoxhelmClient.submit_transcription_job

    def replaced(self, **kwargs):
        job = original(self, **kwargs)
        TranscriptGeneration.objects.update(status=Status.QUEUED)
        return job

    monkeypatch.setattr(VoxhelmClient, "submit_transcription_job", replaced)

    generation = generate(audio)

    assert (generation.status, generation.voxhelm_job_id) == (Status.QUEUED, "")


def test_the_command_finds_its_job_after_an_interruption(voxhelm, audio, monkeypatch):
    def interrupted(self, job_id):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(VoxhelmClient, "wait_for_job", interrupted)
        VoxhelmTranscriptService().generate_for_audio(audio)
    voxhelm.succeed()

    result = VoxhelmTranscriptService().generate_for_audio(audio)

    assert (result.job_id, result.source_url) == ("job-1", "")
    assert (len(voxhelm.jobs), voxhelm.requests.count("POST /v1/uploads")) == (1, 1)


def test_the_time_limit_of_the_command_starts_after_the_upload(voxhelm, audio, monkeypatch):
    uploaded_at = []
    original = VoxhelmClient.stage_upload

    def stage_upload(self, *args, **kwargs):
        upload_id = original(self, *args, **kwargs)
        uploaded_at.append(timezone.now())
        return upload_id

    def wait_for_job(self, job_id):
        voxhelm.succeed()
        return self.get_job(job_id)

    monkeypatch.setattr(VoxhelmClient, "stage_upload", stage_upload)
    monkeypatch.setattr(VoxhelmClient, "wait_for_job", wait_for_job)
    VoxhelmTranscriptService().generate_for_audio(audio)

    assert TranscriptGeneration.objects.get().started_at > uploaded_at[0]


def test_an_audio_can_be_submitted_without_a_generation(voxhelm, audio):
    assert VoxhelmTranscriptService().submit_for_audio(audio).job_id == "job-1"


@pytest.fixture
def two_speakers(episode, settings):
    settings.CAST_VOXHELM_DIARIZATION_ENABLED = True
    settings.CAST_VOXHELM_KNOWN_SPEAKER_ENABLED = True
    settings.MEDIA_URL = "https://media.example.com/"
    for name in ("Anna", "Ben"):
        contributor = Contributor.objects.create(display_name=name, slug=name.lower())
        EpisodeContributor.objects.create(episode=episode, contributor=contributor)
        ContributorVoiceReference.objects.create(
            contributor=contributor,
            source_audio=episode.podcast_audio,
            start_seconds=1,
            end_seconds=2,
            status=ContributorVoiceReference.Status.APPROVED,
            consent_confirmed=True,
        )
    return episode


def test_voice_samples_stay_behind_and_voices_are_still_told_apart(voxhelm, two_speakers, generate, caplog):
    generation = generate(two_speakers.podcast_audio, episode=two_speakers)

    assert generation.status == Status.RUNNING
    assert voxhelm.jobs[0]["payload"]["diarization"] == {"enabled": True, "num_speakers": 2}
    assert generation.task_ref.endswith("-diarized-2-speakers")
    assert "no voice references were sent" in caplog.text
    assert "accepts them only as URLs" in caplog.text


@pytest.mark.parametrize("uploads, samples", [(True, 0), (False, 2)])
def test_editors_see_that_voice_samples_stay_behind(two_speakers, settings, rf, site, uploads, samples):
    settings.CAST_VOXHELM_UPLOAD_AUDIO = uploads
    audio = two_speakers.podcast_audio

    readiness = get_generation_readiness(request=rf.get("/"), audio=audio, episode=two_speakers)
    configuration = configuration_payload(draft=two_speakers, audio=audio, site=site)

    assert readiness["voice_sample_count"] == configuration["known_speaker_count"] == samples
    assert readiness["missing_voice_samples"] == (["Anna", "Ben"] if uploads else [])


def test_a_file_above_the_limit_is_not_sent(voxhelm, audio, generate, settings):
    settings.CAST_VOXHELM_UPLOAD_MAX_BYTES = 1024
    generation = generate(audio)

    assert generation.status == Status.FAILED
    assert generation.error_message.startswith("The audio file is too large to transcribe: ")
    assert generation.error_message.endswith("allowed are 1.0\xa0KB.")
    assert voxhelm.requests == []


@pytest.mark.parametrize("size", [100, 5 * 1024 * 1024])
def test_a_refusal_by_voxhelm_names_its_reason(voxhelm, audio, size):
    """The larger file is refused with 413 while it is still being sent."""
    voxhelm.max_upload_bytes = 99
    upload = AudioUpload(audio, "mp3", stored_file(size), size)

    with pytest.raises(VoxhelmError, match=r"^Voxhelm does not accept the audio file \(.*\): .* limit"):
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))


def test_the_page_of_a_proxy_does_not_end_up_in_the_message(voxhelm, audio, monkeypatch):
    def answer(http):
        http.rfile.read(int(http.headers["Content-Length"]))
        return 413, b"<html>nginx</html>"

    monkeypatch.setattr(voxhelm, "answer", answer)
    upload = AudioUpload(audio, "mp3", stored_file(10), 10)

    with pytest.raises(VoxhelmError, match=r"\): HTTP 413$"):
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))


def test_a_wrong_token_is_reported_as_such(voxhelm, audio):
    upload = AudioUpload(audio, "mp3", stored_file(10), 10)

    with pytest.raises(VoxhelmError, match="status 401: .*Invalid bearer token") as error:
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key="wrong"))
    assert error.value.status_code == 401


def test_an_incomplete_upload_is_not_used(voxhelm, audio, monkeypatch):
    stage = voxhelm.stage
    monkeypatch.setattr(voxhelm, "stage", lambda http: {**stage(http), "size_bytes": 9})
    upload = AudioUpload(audio, "mp3", stored_file(10), 10)

    with pytest.raises(VoxhelmError, match="did not confirm the complete upload"):
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))


def stored_file(size, *, read_size=None, error=None):
    """A file in a storage that never holds more than one piece of it."""

    class Source:
        def __init__(self):
            self.left = size if read_size is None else read_size

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            pass

        def read(self, count):
            if error is not None:
                raise error
            count = min(count, self.left)
            self.left -= count
            return bytes(count)

    storage = SimpleNamespace(size=lambda name: size, open=lambda name, mode: Source())
    return SimpleNamespace(name="cast_audio/a.mp3", storage=storage)


def test_a_large_file_is_never_in_memory(voxhelm, audio):
    size = 64 * 1024 * 1024
    upload = AudioUpload(audio, "mp3", stored_file(size), size)
    client = VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN)

    tracemalloc.start()
    try:
        upload.stage(client)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert voxhelm.uploads.popitem()[1]["size_bytes"] == size
    assert peak < 8 * 1024 * 1024


def test_a_file_on_s3_is_read_from_its_object(voxhelm, audio):
    """The file of django-storages would first load everything."""
    body = io.BytesIO(b"from S3")
    s3_file = ContentFile(b"")
    s3_file.obj = SimpleNamespace(get=lambda: {"Body": body})
    file = SimpleNamespace(name="a.mp3", storage=SimpleNamespace(open=lambda name, mode: s3_file))

    AudioUpload(audio, "mp3", file, 7).stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))

    assert voxhelm.uploads.popitem()[1]["sha256"] == hashlib.sha256(b"from S3").hexdigest()
    assert body.closed


@pytest.mark.parametrize("read_size", [9, 11])
def test_a_file_that_changes_during_the_upload_is_refused(voxhelm, audio, read_size):
    upload = AudioUpload(audio, "mp3", stored_file(10, read_size=read_size), 10)

    with pytest.raises(VoxhelmError, match="changed while it was uploaded"):
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))
    assert voxhelm.uploads == {}


def test_an_error_of_the_storage_is_not_blamed_on_voxhelm(voxhelm, audio):
    upload = AudioUpload(audio, "mp3", stored_file(10, error=ConnectionResetError("storage")), 10)

    with pytest.raises(VoxhelmError, match="could not be read from the media storage"):
        upload.stage(VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN))


def test_files_that_cannot_be_transcribed_are_refused_before_the_upload(audio):
    audio.m4a = "cast_audio/gone.m4a"
    with pytest.raises(VoxhelmError, match="could not be read from the media storage"):
        AudioUpload.for_audio(audio, max_bytes=1)
    audio.m4a = SimpleNamespace(name="cast_audio/empty.m4a", storage=stored_file(0).storage)
    empty = SimpleNamespace(uploaded_audio_files=[("m4a", audio.m4a)])
    with pytest.raises(VoxhelmError, match="is empty"):
        AudioUpload.for_audio(empty, max_bytes=1)
    with pytest.raises(VoxhelmError, match="has no file"):
        AudioUpload.for_audio(SimpleNamespace(uploaded_audio_files=[]), max_bytes=1)


def test_every_audio_format_has_a_type_that_voxhelm_accepts(voxhelm, audio):
    client = VoxhelmClient(api_base=voxhelm.url, api_key=TOKEN)
    for audio_format in Audio.audio_formats:
        assert AudioUpload(audio, audio_format, stored_file(10), 10).stage(client)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_an_unreachable_voxhelm_is_a_connection_error(audio, voxhelm, scheme):
    upload = AudioUpload(audio, "mp3", stored_file(10), 10)
    client = VoxhelmClient(api_base=f"{scheme}://127.0.0.1:1", api_key=TOKEN)

    with pytest.raises(VoxhelmConnectionError, match="could not be uploaded to Voxhelm"):
        upload.stage(client)


def test_a_connection_reset_before_the_request_has_no_answer(monkeypatch):
    def connect(self):
        raise ConnectionResetError("reset")

    monkeypatch.setattr("http.client.HTTPConnection.connect", connect)

    with pytest.raises(URLError, match="reset"):
        open_upload(Request("http://voxhelm.example/", data=b"audio"), timeout=1)


def test_a_failed_tls_handshake_keeps_its_reason():
    with socket.create_server(("127.0.0.1", 0)) as server:

        def hang_up():
            connection, _address = server.accept()
            connection.recv(9999)
            connection.close()

        thread = threading.Thread(target=hang_up)
        thread.start()
        with pytest.raises(URLError) as error:
            open_upload(Request(f"https://127.0.0.1:{server.getsockname()[1]}/", data=b"audio"), timeout=5)
        thread.join()

    assert isinstance(error.value.reason, (SSLEOFError, ConnectionResetError))


def test_the_settings_come_from_django_or_the_environment(settings, monkeypatch, site):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"

    def client():
        client = VoxhelmClient.from_settings(request_or_site=site)
        return client.upload_audio, client.priority, client.upload_max_bytes

    assert client() == (False, "normal", 16 * 1024**3)
    for name, value in (("UPLOAD_AUDIO", ""), ("PRIORITY", ""), ("UPLOAD_MAX_BYTES", "")):
        monkeypatch.setenv(f"CAST_VOXHELM_{name}", value)
    assert client() == (False, "normal", 16 * 1024**3)
    for name, value in (("UPLOAD_AUDIO", "true"), ("PRIORITY", "Low"), ("UPLOAD_MAX_BYTES", "1000")):
        monkeypatch.setenv(f"CAST_VOXHELM_{name}", value)
    assert client() == (True, "low", 1000)
    settings.CAST_VOXHELM_UPLOAD_AUDIO = False
    settings.CAST_VOXHELM_PRIORITY = "high"
    settings.CAST_VOXHELM_UPLOAD_MAX_BYTES = 2000
    assert client() == (False, "high", 2000)


def test_editors_cannot_change_uploads_or_priority():
    fields = {field.name for field in VoxhelmSettings._meta.get_fields()}

    assert not [name for name in fields if "upload" in name or "priority" in name]


@pytest.mark.parametrize(
    "name, value", [("PRIORITY", "urgent"), ("UPLOAD_MAX_BYTES", "0"), ("UPLOAD_MAX_BYTES", "1 GB")]
)
def test_wrong_settings_are_reported(settings, name, value):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    setattr(settings, f"CAST_VOXHELM_{name}", value)

    with pytest.raises(ImproperlyConfigured, match=f"CAST_VOXHELM_{name} must be"):
        VoxhelmClient.from_settings()


def test_the_client_refuses_an_unknown_priority():
    with pytest.raises(ValueError, match="low, normal, high"):
        VoxhelmClient(api_base="https://voxhelm.example", api_key="secret", priority="urgent")
