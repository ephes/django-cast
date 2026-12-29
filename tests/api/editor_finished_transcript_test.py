"""PUT a finished transcript, and what keeps it from overwriting the work of somebody else."""

import json
import threading
import time
from datetime import timedelta
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from cast.api.editor import transcripts as editor_transcripts
from cast.api.editor.media import audio_files_revision
from cast.models import Audio, Contributor, EpisodeContributor, Transcript, TranscriptGeneration
from cast.transcripts.versions import read_previous
from cast.voxhelm.service import StaleTranscriptAttempt, VoxhelmTranscriptService
from tests.factories import EpisodeFactory

WEBVTT = """WEBVTT

NOTE Transcription by a synthetic service

00:00:00.690 --> 00:00:03.140
<v Ada Example>Hello and welcome.

00:00:03.500 --> 00:00:05.000
<v Grace & Co>Good to be here.
"""
SRT = "1\n00:00:01,000 --> 00:00:02,000\nSpeaker 1: Hello.\n"
PODLOVE = json.dumps({"transcripts": [{"start_ms": 1000, "end_ms": 2000, "speaker": "Ada Example", "text": "Hello."}]})
PODCASTINDEX = json.dumps(
    {"version": "1.0.0", "segments": [{"startTime": 1, "endTime": 2, "speaker": "Ada Example", "body": "Hello."}]}
)


def transcript_url(episode) -> str:
    return reverse("cast:api:editor_episode_transcript", kwargs={"pk": episode.pk})


def source(audio) -> dict[str, object]:
    """What a program remembers of the recording that its transcript was made from."""
    if audio is None:
        return {"audio": 1, "base_files_revision": "unknown"}
    return {"audio": audio.pk, "base_files_revision": audio_files_revision(Audio.objects.get(pk=audio.pk))}


def put(client, episode, content=WEBVTT, *, name="episode.vtt", **data):
    upload = SimpleUploadedFile(name, content if isinstance(content, bytes) else content.encode())
    data = {"transcript": upload, **source(episode.podcast_audio), **data}
    return client.put(transcript_url(episode), data, format="multipart")


def choose_another_audio(episode) -> Audio:
    """What an editor does in Wagtail: a new version of the draft with a second recording."""
    other = Audio(user=episode.podcast_audio.user, title="Second cut", mp3=ContentFile(b"second", "second.mp3"))
    other.save(duration=False)
    draft = episode.get_latest_revision_as_object()
    draft.podcast_audio = other
    draft.save_revision()
    return other


def replace_file(audio, content=b"a new cut", name="new.mp3") -> None:
    audio = Audio.objects.get(pk=audio.pk)
    audio.mp3 = ContentFile(content, name)
    audio.save(duration=False)


def stored(episode) -> Transcript:
    return Transcript.objects.get(audio=episode.podcast_audio_id)


@pytest.fixture
def client(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    return api_client


@pytest.fixture
def draft(episode):
    episode.live = False
    episode.save()
    episode.save_revision()
    return episode


def add_contributor(episode, name, slug):
    contributor = Contributor.objects.create(display_name=name, slug=slug)
    EpisodeContributor.objects.create(episode=episode, contributor=contributor)
    return contributor


@pytest.mark.django_db
class TestPutTranscript:
    def test_options_names_put(self, client, draft):
        assert "PUT" in client.options(transcript_url(draft))["Allow"]

    def test_webvtt_becomes_all_three_formats(self, client, draft):
        assert client.get(transcript_url(draft)).json()["transcript"] is None
        ada = add_contributor(draft, "Ada Example", "ada")

        response = put(client, draft, base_revision="")

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["changed"] is True
        assert data["generation"] is None
        transcript = stored(draft)
        assert transcript.collection == draft.podcast_audio.collection
        assert [row["speaker"] for row in transcript.podlove_data["transcripts"]] == ["Ada Example", "Grace & Co"]
        assert [row["speakerDesignation"] for row in transcript.dote_data["lines"]] == ["Ada Example", "Grace & Co"]
        assert "<v Ada Example>Hello and welcome.\n" in transcript._load_text_file("vtt")
        assert data["transcript"]["complete"] is True
        assert data["transcript"]["speaker_labels"] == ["Ada Example", "Grace & Co"]
        # The name of a contributor of the episode is assigned, the other one waits for an editor.
        people = {row["speaker_label"]: row["contributor"] for row in data["transcript"]["speaker_mappings"]}
        assert people == {"Ada Example": {"id": ada.pk, "slug": "ada"}, "Grace & Co": None}
        # GET answers the same, without ``changed``.
        assert client.get(transcript_url(draft)).json() == {k: v for k, v in data.items() if k != "changed"}

    @pytest.mark.parametrize(
        ("name", "content"),
        [("a.srt", SRT), ("a.json", PODLOVE), ("a.json", PODCASTINDEX), ("a.vtt", "\ufeff" + WEBVTT)],
        ids=["srt", "podlove", "podcastindex", "webvtt-bom"],
    )
    def test_accepts_the_other_formats(self, client, draft, name, content):
        response = put(client, draft, content, name=name, base_revision="")
        assert response.status_code == 201, response.content
        # SRT has no names of its own; only such a prefix counts as a speaker.
        speaker = "Speaker 1" if name == "a.srt" else "Ada Example"
        assert speaker in response.json()["transcript"]["speaker_labels"]
        assert response.json()["transcript"]["complete"] is True

    def test_repeating_after_a_lost_answer_changes_nothing(self, client, draft, django_capture_on_commit_callbacks):
        first = put(client, draft, base_revision="").json()["transcript"]
        files = {name: getattr(stored(draft), name).name for name in ("podlove", "dote", "vtt", "previous_version")}

        with django_capture_on_commit_callbacks(execute=True):
            responses = [put(client, draft, base_revision=revision) for revision in ("", first["revision"], "other")]

        for response in responses:
            assert response.status_code == 200
            assert response.json()["changed"] is False
            assert response.json()["transcript"] == first
        assert files == {name: getattr(stored(draft), name).name for name in files}

    def test_repeating_is_safe_while_a_generation_runs(self, client, draft):
        put(client, draft, base_revision="")
        TranscriptGeneration.objects.create(audio=draft.podcast_audio, task_ref="a", status="running")
        response = put(client, draft, base_revision="")
        assert response.status_code == 200
        assert response.json()["changed"] is False
        assert response.json()["generation"]["active"] is True

    def test_replaces_the_known_transcript_and_keeps_it_as_previous_version(self, client, draft):
        revision = put(client, draft, base_revision="").json()["transcript"]["revision"]

        response = put(client, draft, WEBVTT.replace("Hello", "Hi"), base_revision=revision)

        assert response.status_code == 200, response.content
        assert response.json()["changed"] is True
        assert response.json()["transcript"]["revision"] != revision
        transcript = stored(draft)
        assert "Hi and welcome." in transcript._load_text_file("vtt")
        assert set(read_previous(transcript)["files"]) == {"podlove", "dote", "vtt"}

    @pytest.mark.parametrize("known", [False, True], ids=["none-expected", "older-revision"])
    def test_refuses_to_overwrite_a_correction_by_hand(self, client, draft, known):
        revision = put(client, draft, base_revision="").json()["transcript"]["revision"]
        stored(draft).correct_passage_text(690, "Corrected by hand.")

        data = {"base_revision": revision} if known else {}
        response = put(client, draft, WEBVTT.replace("Hello", "Hi"), **data)

        assert response.status_code == 409
        assert response.json()["code"] == "revision_conflict"
        assert "Corrected by hand." in stored(draft)._load_text_file("vtt")
        # The new state is the one to send after a look at it.
        revision = client.get(transcript_url(draft)).json()["transcript"]["revision"]
        assert put(client, draft, base_revision=revision).json()["changed"] is True

    def test_refuses_to_overwrite_a_correction_made_while_the_file_was_read(self, client, draft, mocker):
        revision = put(client, draft, base_revision="").json()["transcript"]["revision"]
        read = editor_transcripts.submitted_artifacts

        def correct_meanwhile(request):
            stored(draft).correct_passage_text(690, "Corrected by hand.")
            return read(request)

        mocker.patch.object(editor_transcripts, "submitted_artifacts", side_effect=correct_meanwhile)
        response = put(client, draft, WEBVTT.replace("Hello", "Hi"), base_revision=revision)
        assert response.json()["code"] == "revision_conflict"
        assert "Corrected by hand." in stored(draft)._load_text_file("vtt")

    @pytest.mark.parametrize("target", ["contributor", "display_name"])
    def test_a_name_given_to_a_voice_counts_as_an_edit(self, client, draft, target):
        content = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Speaker 1>Hello.\n"
        revision = put(client, draft, content, base_revision="").json()["transcript"]["revision"]
        named = add_contributor(draft, "Ada Example", "ada") if target == "contributor" else "A guest"
        mapping = stored(draft).speaker_mappings.get()
        setattr(mapping, target, named)
        mapping.review_state = "approved"
        mapping.save()

        response = put(client, draft, content.replace("Hello", "Hi"), base_revision=revision)

        assert response.status_code == 409
        assert response.json()["code"] == "revision_conflict"

    def test_the_automatic_assignment_of_a_speaker_is_no_edit(self, client, draft):
        revision = put(client, draft, base_revision="").json()["transcript"]["revision"]
        add_contributor(draft, "Ada Example", "ada")
        stored(draft).sync_speaker_mappings()  # as opening the transcript in the admin does
        assert stored(draft).speaker_mappings.filter(review_state="approved").count() == 1
        assert client.get(transcript_url(draft)).json()["transcript"]["revision"] == revision

    def test_refuses_a_revision_of_a_transcript_that_is_gone(self, client, draft):
        revision = put(client, draft, base_revision="").json()["transcript"]["revision"]
        stored(draft).delete()
        response = put(client, draft, base_revision=revision)
        assert response.status_code == 409
        assert response.json()["code"] == "revision_conflict"
        assert not Transcript.objects.filter(audio=draft.podcast_audio).exists()

    @pytest.mark.parametrize("status", ["queued", "running"])
    def test_refuses_while_a_generation_waits_or_runs(self, client, draft, status):
        TranscriptGeneration.objects.create(audio=draft.podcast_audio, task_ref="a", status=status)
        response = put(client, draft, base_revision="")
        assert response.status_code == 409
        assert response.json()["code"] == "generation_active"
        assert not Transcript.objects.filter(audio=draft.podcast_audio).exists()
        assert TranscriptGeneration.objects.get().status == status

    @pytest.mark.parametrize("already_stored", [False, True])
    def test_an_interrupted_generation_cannot_replace_it_later(self, client, draft, mocker, settings, already_stored):
        if already_stored:
            put(client, draft, base_revision="")
        settings.CAST_VOXHELM_STALE_AFTER = 1
        generation = TranscriptGeneration.objects.create(audio=draft.podcast_audio, task_ref="a", status="running")
        attempt = generation.attempt_id
        long_ago = timezone.now() - timedelta(hours=1)
        TranscriptGeneration.objects.update(started_at=long_ago, updated_at=long_ago)

        response = put(client, draft, base_revision="")
        assert response.status_code == (200 if already_stored else 201)
        assert response.json()["generation"]["status"] == "failed"

        generation.refresh_from_db()
        assert generation.status == "failed"
        assert generation.error_message == "Somebody sent a finished transcript instead."
        assert generation.attempt_id != attempt  # a late answer about it finds nothing to bring back
        service = VoxhelmTranscriptService(client=SimpleNamespace(download_artifact=mocker.Mock(return_value=b"{}")))
        job = {"id": "1", "state": "succeeded"}
        mocker.patch("cast.voxhelm.service.require_artifact_path", return_value="path")
        with pytest.raises(StaleTranscriptAttempt):
            service.complete_audio_job(
                draft.podcast_audio,
                job_id="1",
                source_url="",
                initial_job_payload=job,
                generation_id=generation.pk,
                attempt_id=str(generation.attempt_id),
            )

    def test_a_refused_transcript_leaves_an_interrupted_generation_alone(self, client, draft, settings):
        put(client, draft, base_revision="")
        settings.CAST_VOXHELM_STALE_AFTER = 1
        TranscriptGeneration.objects.create(audio=draft.podcast_audio, task_ref="a", status="running")
        long_ago = timezone.now() - timedelta(hours=1)
        TranscriptGeneration.objects.update(started_at=long_ago, updated_at=long_ago)
        response = put(client, draft, WEBVTT.replace("Hello", "Hi"), base_revision="")
        assert response.json()["code"] == "revision_conflict"
        assert TranscriptGeneration.objects.get().status == "running"

    def test_a_finished_generation_is_protected_like_any_transcript(self, client, draft):
        put(client, draft, base_revision="")
        TranscriptGeneration.objects.create(audio=draft.podcast_audio, task_ref="a", status="succeeded")
        response = put(client, draft, WEBVTT.replace("Hello", "Hi"), base_revision="")
        assert response.json()["code"] == "revision_conflict"
        assert TranscriptGeneration.objects.get().status == "succeeded"

    def test_never_asks_voxhelm(self, client, draft, mocker):
        enqueue = mocker.patch.object(editor_transcripts, "enqueue_audio_transcript_generation")
        put(client, draft, base_revision="")
        enqueue.assert_not_called()
        assert not TranscriptGeneration.objects.exists()

    @pytest.mark.parametrize(
        ("content", "code"),
        [("no times", "invalid"), ("{", "invalid"), (b"\xff\xfe", "invalid"), ("x" * (10 * 1024**2 + 1), None)],
        ids=["text", "json", "encoding", "size"],
    )
    def test_refuses_an_unusable_file(self, client, draft, content, code):
        response = put(client, draft, content, base_revision="")
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"
        assert [error["code"] for error in response.json()["errors"]["transcript"]] == [code or "file_too_large"]
        assert not Transcript.objects.filter(audio=draft.podcast_audio).exists()

    @pytest.mark.parametrize("files", [[], ["other"], ["transcript", "other"]], ids=["none", "misnamed", "two"])
    def test_needs_exactly_one_file(self, client, draft, files):
        data = {name: SimpleUploadedFile("a.vtt", WEBVTT.encode()) for name in files} | source(draft.podcast_audio)
        response = client.put(transcript_url(draft), {"base_revision": "", **data}, format="multipart")
        assert response.status_code == 400
        assert response.json()["errors"]["transcript"][0]["code"] == "required"

    def test_needs_podcast_audio(self, client, unpublished_episode_without_audio):
        response = put(client, unpublished_episode_without_audio, base_revision="")
        assert response.status_code == 400
        assert list(response.json()["errors"]) == ["podcast_audio"]

    def test_needs_the_write_scope(self, api_client, admin_user, draft):
        for scope, status in (("read", 403), ("write", 201)):
            api_client.force_authenticate(user=admin_user, token=SimpleNamespace(scope=scope))
            assert put(api_client, draft, base_revision="").status_code == status

    def test_needs_the_permission_to_change_the_audio(self, api_client, scoped_editor_audio, podcast, user):
        actor, audio, _ = scoped_editor_audio
        page = EpisodeFactory(parent=podcast, title="Draft", slug="draft", podcast_audio=audio, live=False)
        page.save_revision(user=actor)
        api_client.force_authenticate(user=actor)
        assert put(api_client, page, base_revision="").status_code == 201
        Audio.objects.filter(pk=audio.pk).update(user=user)
        assert put(api_client, page, base_revision="").json()["code"] == "permission_denied"


@pytest.mark.django_db
class TestOnlyForItsRecording:
    """A transcript is for the recording that it was made from, whatever the episode has by now."""

    CODE = (409, "audio_changed")

    @staticmethod
    def answer(response):
        return response.status_code, response.json()["code"]

    def test_the_answers_name_the_recording(self, client, draft):
        audio = client.get(reverse("cast:api:editor_media_audio_detail", args=[draft.podcast_audio_id])).json()
        assert client.get(transcript_url(draft)).json()["audio"] == {
            "id": audio["id"],
            "files_revision": audio["files_revision"],
        }
        named = {"audio": audio["id"], "base_files_revision": audio["files_revision"]}
        assert put(client, draft, base_revision="", **named).json()["audio"]["id"] == audio["id"]

    @pytest.mark.parametrize("field", ["audio", "base_files_revision"])
    @pytest.mark.parametrize("empty", [False, True])
    def test_a_program_has_to_name_it(self, client, draft, field, empty):
        data = {"transcript": SimpleUploadedFile("a.vtt", WEBVTT.encode()), **source(draft.podcast_audio)}
        if empty:
            data[field] = ""
        else:
            del data[field]
        response = client.put(transcript_url(draft), data, format="multipart")
        assert response.status_code == 400
        assert {name: errors[0]["code"] for name, errors in response.json()["errors"].items()} == {field: "required"}
        assert not Transcript.objects.exists()

    def test_repeating_it_after_the_episode_got_another_audio(self, client, draft):
        sent = source(draft.podcast_audio)
        assert put(client, draft, base_revision="", **sent).status_code == 201
        other = choose_another_audio(draft)
        assert self.answer(put(client, draft, base_revision="", **sent)) == self.CODE
        # The other audio with the files of the first one is no recording that anybody has.
        assert self.answer(put(client, draft, base_revision="", **sent | {"audio": other.pk})) == self.CODE
        assert Transcript.objects.get().audio_id == sent["audio"]
        assert put(client, draft, base_revision="", **source(other)).status_code == 201

    @pytest.mark.parametrize("change", ["another audio", "another file", "no audio"])
    def test_a_change_while_the_file_is_read(self, client, draft, mocker, change):
        read = editor_transcripts.submitted_artifacts

        def change_meanwhile(request):
            if change == "another audio":
                choose_another_audio(draft)
            elif change == "another file":
                replace_file(draft.podcast_audio)
            else:
                page = draft.get_latest_revision_as_object()
                page.podcast_audio = None
                page.save_revision(clean=False)
            return read(request)

        mocker.patch.object(editor_transcripts, "submitted_artifacts", side_effect=change_meanwhile)
        response = put(client, draft, base_revision="")
        if change == "no audio":
            assert response.status_code == 400
            assert list(response.json()["errors"]) == ["podcast_audio"]
        else:
            assert self.answer(response) == self.CODE
        assert not Transcript.objects.exists()

    def test_a_file_that_was_replaced_twice_under_its_name(
        self, client, draft, mocker, django_capture_on_commit_callbacks
    ):
        """As in the CMS and in the API, where the third file has the name of the first one, which is deleted."""
        mocker.patch("cast.models.audio.run_media_probe", return_value=CompletedProcess([], 0, stdout=b"9.000000\n"))
        url = reverse("cast:api:editor_media_audio_detail", args=[draft.podcast_audio_id])
        revisions = []
        for cut in (b"one", b"two", b"three"):
            file = SimpleUploadedFile("episode.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + cut, "audio/mpeg")
            cache.clear()  # the reservation of the upload before
            with django_capture_on_commit_callbacks(execute=True):
                response = client.patch(url, {"mp3": file}, format="multipart")
            assert response.status_code == 200, response.content
            revisions.append(response.json()["files_revision"])
        assert len(set(revisions)) == 3
        sent = source(draft.podcast_audio) | {"base_files_revision": revisions[0]}
        assert self.answer(put(client, draft, base_revision="", **sent)) == self.CODE
        assert not Transcript.objects.exists()

    def test_the_storage_is_not_asked(self, client, draft, mocker):
        mocker.patch("django.core.files.storage.FileSystemStorage.size", side_effect=RuntimeError("bucket is away"))
        url = reverse("cast:api:editor_media_audio_detail", args=[draft.podcast_audio_id])
        assert client.get(url).json()["files_revision"] == source(draft.podcast_audio)["base_files_revision"]

    def test_other_changes_of_the_audio_and_the_episode_do_not_matter(self, client, draft):
        sent = source(draft.podcast_audio)
        client.patch(
            reverse("cast:api:editor_media_audio_detail", args=[sent["audio"]]),
            {"title": "By hand", "chaptermarks": "00:00:01 Intro"},
        )
        page = draft.get_latest_revision_as_object()
        page.title = "By hand"
        page.save_revision()
        assert put(client, draft, base_revision="", **sent).status_code == 201


def wait_until_locked(pids):
    """Return as soon as the request of the other thread waits for a row of this transaction."""
    deadline = time.monotonic() + 10
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute("SELECT pg_stat_clear_snapshot()")  # else a transaction sees the first look again
            cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = ANY(%s)", [pids])
            if cursor.fetchone() == ("Lock",):
                return
            time.sleep(0.02)
    pytest.fail("The request never waited for the edit")


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row-lock semantics")
@pytest.mark.parametrize("change", [choose_another_audio, lambda draft: replace_file(draft.podcast_audio)])
def test_postgres_waits_for_another_recording_and_refuses(pg_editor_actors, podcast, audio, change):
    admin_user, _blog = pg_editor_actors
    draft = EpisodeFactory(parent=podcast, title="Draft", slug="draft", podcast_audio=audio, live=False)
    draft.save_revision(user=admin_user)
    client = APIClient()
    client.force_authenticate(user=admin_user)
    sent = source(audio)
    responses, pids = [], []

    def send():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pids.append(cursor.fetchone()[0])
            responses.append(put(client, draft, base_revision="", **sent))
        finally:
            close_old_connections()

    thread = threading.Thread(target=send)
    with transaction.atomic():
        change(draft)
        thread.start()
        wait_until_locked(pids)
    thread.join(timeout=20)
    assert [(response.status_code, response.json()["code"]) for response in responses] == [(409, "audio_changed")]
    assert not Transcript.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row-lock semantics")
@pytest.mark.parametrize("edited", ["transcript", "audio"])
def test_postgres_waits_for_an_edit_by_hand_and_keeps_it(pg_editor_actors, podcast, audio, edited):
    admin_user, _blog = pg_editor_actors
    draft = EpisodeFactory(parent=podcast, title="Draft", slug="draft", podcast_audio=audio, live=False)
    draft.save_revision(user=admin_user)
    client = APIClient()
    client.force_authenticate(user=admin_user)
    detail_url = reverse("cast:api:editor_media_audio_detail", kwargs={"pk": audio.pk})
    transcript_revision = put(client, draft, base_revision="").json()["transcript"]["revision"]
    metadata_revision = client.get(detail_url).json()["metadata_revision"]
    responses = []
    pids = []

    def send():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pids.append(cursor.fetchone()[0])
            if edited == "transcript":
                response = put(client, draft, WEBVTT.replace("Hello", "Hi"), base_revision=transcript_revision)
            else:
                response = client.patch(detail_url, {"title": "API", "base_metadata_revision": metadata_revision})
            responses.append(response)
        finally:
            close_old_connections()

    thread = threading.Thread(target=send)
    with transaction.atomic():
        if edited == "transcript":
            stored(draft).correct_passage_text(690, "Corrected by hand.")
        else:
            Audio.objects.filter(pk=audio.pk).update(title="By hand")
        thread.start()
        wait_until_locked(pids)
    thread.join(timeout=20)

    assert [(response.status_code, response.json()["code"]) for response in responses] == [(409, "revision_conflict")]
    if edited == "transcript":
        assert "Corrected by hand." in stored(draft)._load_text_file("vtt")
    else:
        assert Audio.objects.get(pk=audio.pk).title == "By hand"
