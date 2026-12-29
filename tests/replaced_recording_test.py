"""A finished transcript and chapter marks do not fit once their audio gets another recording."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from wagtail.models import GroupCollectionPermission

from cast.devdata import create_transcript
from cast.models import Audio, ChapterMark, Transcript, TranscriptGeneration
from cast.transcripts.services import add_missing_feed_formats
from cast.transcripts.versions import replace_artifacts, restore
from cast.voxhelm import TranscriptSubmission
from tests.api.editor_audio_update_helpers import OGG_CONTENT, oga_upload

pytestmark = pytest.mark.django_db

OLD = {"transcripts": [{"text": "Old words", "start_ms": 1000, "end_ms": 2000, "speaker": "Speaker 1"}]}
NEW = {"podlove": b'{"transcripts": [{"text": "New words"}]}'}


@pytest.fixture
def transcript(audio):
    return create_transcript(audio=audio, podlove=OLD)


@pytest.fixture
def chapter(audio):
    return ChapterMark.objects.create(audio=audio, start="00:01:00", title="Old chapter")


@pytest.fixture(autouse=True)
def no_probe(mocker):
    mocker.patch.object(Audio, "create_duration")


def replace_file(audio, name="m4a", content=b"new cut", **save_kwargs):
    audio = Audio.objects.get(pk=audio.pk)
    setattr(audio, name, ContentFile(content, name=f"new-cut.{name}") if content else "")
    audio.save(duration=False, **save_kwargs)
    return audio


def marks(audio):
    """Whether the transcript and the chapter marks count as outdated."""
    current = Audio.objects.get(pk=audio.pk)
    return current.transcript.outdated_since is not None, current.chapters_outdated_since is not None


class TestWhatIsAnotherRecording:
    def test_nothing_is_outdated_at_first(self, audio, transcript, chapter):
        assert marks(audio) == (False, False)

    @pytest.mark.parametrize("save_kwargs", [{}, {"update_fields": ["m4a"]}])
    def test_replaced_file(self, audio, transcript, chapter, save_kwargs):
        words = transcript.podlove.name

        saved = replace_file(audio, **save_kwargs)

        assert marks(audio) == (True, True)
        assert saved.recording_replaced is True
        transcript.refresh_from_db()
        assert transcript.podlove.name == words
        assert transcript.podlove_data == OLD
        assert audio.chapters_as_text == "00:01:00 Old chapter"

    def test_instance_knows_what_the_database_knows(self, audio, transcript, chapter):
        audio = Audio.objects.select_related("transcript").get(pk=audio.pk)
        audio.m4a = ContentFile(b"new cut", name="new-cut.m4a")
        audio.save(duration=False)
        assert audio.transcript.outdated_since == audio.chapters_outdated_since
        assert audio.chapters_outdated_since == Audio.objects.get(pk=audio.pk).chapters_outdated_since is not None

    def test_another_format_is_the_same_recording(self, audio, transcript, chapter):
        saved = replace_file(audio, "mp3")
        assert marks(audio) == (False, False)
        assert saved.recording_replaced is False
        replace_file(audio, "m4a", content=None)
        assert marks(audio) == (False, False)

    def test_same_file_again(self, audio, transcript, chapter):
        with audio.m4a.open("rb") as file:
            content = file.read()
        name = audio.m4a.name
        saved = replace_file(audio, content=content)
        assert saved.m4a.name != name
        assert marks(audio) == (False, False)

    def test_other_content_of_the_same_size(self, audio, transcript, chapter):
        replace_file(audio, content=b"x" * audio.m4a.size)
        assert marks(audio) == (True, True)

    def test_unreadable_file_counts_as_another_one(self, audio, transcript, chapter):
        audio.m4a.storage.delete(audio.m4a.name)
        replace_file(audio)
        assert marks(audio) == (True, True)

    def test_storage_that_overwrites_the_file(self, audio, transcript, chapter, mocker):
        mocker.patch.object(audio.m4a.storage, "save", return_value=audio.m4a.name)
        replace_file(audio)
        assert marks(audio) == (True, True)

    def test_new_format_instead_of_the_old_file(self, audio, transcript, chapter):
        audio.m4a = ""
        audio.mp3 = ContentFile(b"new cut", name="new-cut.mp3")
        audio.save(duration=False)
        assert marks(audio) == (True, True)

    def test_file_after_the_only_one_was_removed(self, audio, transcript, chapter):
        replace_file(audio, content=None)
        assert marks(audio) == (True, True)

    def test_first_file(self, user):
        audio = Audio(user=user, title="No file yet")
        audio.save(duration=False)
        create_transcript(audio=audio, podlove=OLD)
        replace_file(audio)
        assert marks(audio) == (False, False)

    def test_other_changes(self, audio, transcript, chapter):
        audio.title = "Another title"
        audio.save()
        assert marks(audio) == (False, False)

    def test_audio_without_transcript_and_chapters(self, audio, mocker):
        compare = mocker.spy(Audio, "_is_other_recording")
        saved = replace_file(audio)
        assert saved.recording_replaced is False
        assert saved.chapters_outdated_since is None
        compare.assert_not_called()

    def test_known_to_have_no_transcript(self, audio, chapter):
        audio = Audio.objects.select_related("transcript").get(pk=audio.pk)
        assert not hasattr(audio, "transcript")
        audio.m4a = ContentFile(b"new cut", name="new-cut.m4a")
        audio.save(duration=False)
        assert audio.chapters_outdated_since is not None

    def test_nothing_stays_after_a_rollback(self, audio, transcript, chapter):
        with pytest.raises(RuntimeError), transaction.atomic():
            replace_file(audio)
            raise RuntimeError
        assert marks(audio) == (False, False)


class TestTranscriptFitsAgain:
    @pytest.fixture
    def outdated(self, audio, transcript):
        replace_file(audio)
        return Transcript.objects.get(pk=transcript.pk)

    def test_new_files(self, audio, outdated):
        replace_artifacts(outdated, NEW)
        assert outdated.outdated_since is None
        assert marks(audio)[0] is False

    def test_only_one_of_the_files_is_new(self, admin_client, audio, outdated):
        url = reverse("cast-transcript:edit", args=(outdated.pk,))
        data = {"audio": audio.pk, "collection": outdated.collection_id}

        def upload():
            return SimpleUploadedFile("new.vtt", b"WEBVTT\n\n00:01.000 --> 00:02.000\nNew words\n")

        response = admin_client.post(url, {**data, "vtt": upload()}, follow=True)
        assert any("in one go" in str(message) for message in response.context["messages"])
        assert marks(audio)[0] is True

        response = admin_client.post(url, {**data, "vtt": upload(), "podlove-clear": "on"}, follow=True)
        assert not any("in one go" in str(message) for message in response.context["messages"])
        assert marks(audio)[0] is False

    def test_one_file_after_the_other(self, admin_client, audio, outdated):
        url = reverse("cast-transcript:edit", args=(outdated.pk,))
        data = {"audio": audio.pk, "collection": outdated.collection_id}
        vtt = SimpleUploadedFile("new.vtt", b"WEBVTT\n\n00:01.000 --> 00:02.000\nNew words\n")
        podlove = SimpleUploadedFile("new.json", NEW["podlove"])
        for upload in ({"vtt": vtt}, {"podlove": podlove}):
            response = admin_client.post(url, {**data, **upload}, follow=True)
            # Nobody knows that the first one was new already, so the editor has the last word.
            assert any("Keep this transcript" in str(message) for message in response.context["messages"])
        since = Transcript.objects.get(pk=outdated.pk).outdated_since.isoformat()
        admin_client.post(reverse("cast-transcript:keep", args=(outdated.pk,)), {"outdated_since": since})
        assert marks(audio)[0] is False

    def test_removed_file(self, audio, outdated):
        outdated.vtt.save("words.vtt", ContentFile(b"WEBVTT\n"))
        replace_file(audio, content=b"third cut")
        outdated.refresh_from_db()
        outdated.vtt = ""
        outdated.save()
        assert marks(audio)[0] is True

    def test_files_made_from_the_stored_ones(self, audio, outdated):
        assert add_missing_feed_formats(outdated) == ["vtt", "dote"]
        assert marks(audio)[0] is True

    def test_other_changes(self, audio, outdated):
        outdated.save()
        assert marks(audio)[0] is True

    def test_previous_version_of_the_old_recording(self, audio, outdated):
        since = outdated.outdated_since
        replace_artifacts(outdated, NEW)

        restore(outdated)
        assert outdated.podlove_data == OLD
        assert Transcript.objects.get(pk=outdated.pk).outdated_since == since

        restore(outdated)
        assert outdated.podlove_data != OLD
        assert marks(audio)[0] is False

    def test_recording_replaced_after_both_versions(self, audio, transcript):
        replace_artifacts(transcript, NEW)
        replace_file(audio)
        transcript.refresh_from_db()
        since = transcript.outdated_since

        restore(transcript)

        assert transcript.podlove_data == OLD
        assert Transcript.objects.get(pk=transcript.pk).outdated_since == since

    @pytest.mark.parametrize("change", [{"outdated_since": 1}, {"outdated_since": "yesterday"}, {"unknown": 1}])
    def test_invalid_previous_version(self, outdated, change):
        replace_artifacts(outdated, NEW)
        with outdated.previous_version.open("rb") as file:
            data = json.loads(file.read()) | change
        outdated.previous_version.save("previous.json", ContentFile(json.dumps(data).encode()))
        with pytest.raises(ValidationError):
            restore(outdated)


class TestChaptersFitAgain:
    @pytest.fixture
    def outdated(self, audio, chapter):
        return replace_file(audio)

    @staticmethod
    def sync(audio, *chapters, **kwargs):
        rows = [ChapterMark(audio=audio, start=start, title=title) for start, title in chapters]
        ChapterMark.objects.sync_chaptermarks(audio, rows, **kwargs)
        assert Audio.objects.get(pk=audio.pk).chapters_outdated_since == audio.chapters_outdated_since
        return audio.chapters_outdated_since is None

    def test_other_time(self, outdated):
        assert self.sync(outdated, ("00:01:07", "Old chapter"))

    def test_no_chapters(self, outdated):
        assert self.sync(outdated)

    def test_other_title(self, outdated):
        assert not self.sync(outdated, ("00:01:00", "New title"))

    def test_same_marks_on_purpose(self, outdated):
        assert self.sync(outdated, ("00:01:00", "Old chapter"), fit_recording=True)


class TestAudioPage:
    @pytest.fixture
    def save(self, admin_client, audio):
        def save(**changes):
            data = {"title": "Episode", "chaptermarks": audio.chapters_as_text, "collection": audio.collection_id}
            url = reverse("castaudio:edit", args=(audio.pk,))
            response = admin_client.post(url, {**data, **changes}, follow=True)
            return [str(message).split("\n")[0] for message in response.context["messages"]]

        return save

    def test_editor_hears_about_the_new_file(self, save, audio, transcript, chapter):
        messages = save(**{"m4a-clear": "on", "oga": oga_upload("new-cut.oga")})
        assert messages[1:] == [
            "The transcript was made from the audio file before and may not fit the new one.",
            "The chapter marks were made for the audio file before and may not fit the new one.",
        ]
        assert marks(audio) == (True, True)

    def test_new_file_without_a_transcript(self, save, audio, chapter):
        messages = save(**{"m4a-clear": "on", "oga": oga_upload("new-cut.oga")})
        assert messages[1:] == ["The chapter marks were made for the audio file before and may not fit the new one."]

    def test_new_file_and_new_times(self, save, audio, transcript, chapter):
        messages = save(
            **{"m4a-clear": "on", "oga": oga_upload("new-cut.oga"), "chaptermarks": "00:02:00 Old chapter"}
        )
        assert len(messages) == 2
        assert "transcript" in messages[1]
        assert marks(audio) == (True, False)

    def test_chapters_from_the_new_file(self, save, audio, transcript, chapter, mocker):
        found = [{"start": "60.000000", "title": "Old chapter"}]
        mocker.patch.object(Audio, "get_chaptermark_data_from_file", return_value=found)
        save(**{"m4a-clear": "on", "oga": oga_upload("new-cut.oga"), "chaptermarks": ""})
        assert audio.chapters_as_text == "00:01:00 Old chapter"
        assert marks(audio) == (True, False)

    def test_no_message_without_a_new_recording(self, save, audio, transcript, chapter):
        assert len(save()) == 1
        assert len(save(oga=oga_upload())) == 1
        replace_file(audio)
        assert len(save(title="The question is on the page, not after every save")) == 1
        assert marks(audio) == (True, True)

    def test_page_asks_only_when_something_is_outdated(self, admin_client, audio, transcript, chapter):
        url = reverse("castaudio:edit", args=(audio.pk,))
        assert "data-cast-outdated" not in admin_client.get(url).content.decode()
        replace_file(audio)
        page = admin_client.get(url).content.decode()
        assert "data-cast-outdated-transcript" in page
        assert "data-cast-outdated-chapters" in page

    def test_keep_chapters(self, admin_client, audio, transcript, chapter):
        since = replace_file(audio).chapters_outdated_since
        url = reverse("castaudio:keep_chapters", args=(audio.pk,))
        response = admin_client.post(url, {"outdated_since": since.isoformat()})
        assert response.url == reverse("castaudio:edit", args=(audio.pk,))
        assert marks(audio) == (True, False)


class TestKeepTranscript:
    @pytest.fixture
    def url(self, audio, transcript):
        replace_file(audio)
        return reverse("cast-transcript:keep", args=(transcript.pk,))

    def test_keep(self, admin_client, audio, transcript, url):
        since = Transcript.objects.get(pk=transcript.pk).outdated_since.isoformat()
        for _click in range(2):
            response = admin_client.post(f"{url}?next=/cms/somewhere/", {"outdated_since": since}, follow=False)
            assert response.url == "/cms/somewhere/"
            assert marks(audio)[0] is False
        assert transcript.podlove_data == OLD

    def test_recording_was_replaced_again(self, admin_client, audio, transcript, url):
        since = Transcript.objects.get(pk=transcript.pk).outdated_since.isoformat()
        replace_file(audio, content=b"third cut")
        response = admin_client.post(url, {"outdated_since": since}, follow=True)
        assert "replaced again" in str(list(response.context["messages"])[0])
        assert marks(audio)[0] is True

    def test_needs_post(self, admin_client, audio, url):
        assert admin_client.get(url).status_code == 405
        assert marks(audio)[0] is True

    def test_needs_permission(self, admin_client, audio, url):
        since = Transcript.objects.get(audio=audio).outdated_since.isoformat()
        GroupCollectionPermission.objects.filter(permission__codename="change_transcript").delete()
        assert admin_client.post(url, {"outdated_since": since}).status_code == 404
        assert marks(audio)[0] is True


class TestNotice:
    @pytest.fixture
    def submit(self, mocker, settings):
        settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
        settings.CAST_VOXHELM_API_KEY = "test"
        submit = mocker.Mock(return_value=TranscriptSubmission("synthetic", "https://media.example/a", "test", {}))
        mocker.patch(
            "cast.voxhelm.service.VoxhelmTranscriptService",
            return_value=SimpleNamespace(client=SimpleNamespace(diarization_enabled=False), submit_for_audio=submit),
        )
        mocker.patch("cast.voxhelm.service._resolve_completion_task")
        return submit

    @pytest.fixture
    def episode_url(self, episode):
        episode.save_revision()
        return reverse("wagtailadmin_pages:edit", args=(episode.pk,))

    def test_all_pages_ask(self, admin_client, episode_url, episode, audio, transcript, submit):
        pages = {
            episode_url: reverse("cast-voxhelm:generate_episode", args=(episode.pk,)),
            reverse("castaudio:edit", args=(audio.pk,)): reverse("cast-voxhelm:generate_audio", args=(audio.pk,)),
            reverse("cast-transcript:edit", args=(transcript.pk,)): reverse(
                "cast-voxhelm:generate_audio", args=(audio.pk,)
            ),
        }
        listing = reverse("cast-transcript:index")
        for url in pages:
            assert "data-cast-outdated" not in admin_client.get(url).content.decode()
        assert "does not belong" not in admin_client.get(listing).content.decode()
        replace_file(audio)
        for url, generate_url in pages.items():
            page = admin_client.get(url).content.decode()
            assert f'data-action="{generate_url}?next={url.replace("/", "%2F")}"' in page
            assert reverse("cast-transcript:keep", args=(transcript.pk,)) in page
        assert "does not belong" in admin_client.get(listing).content.decode()

    def test_without_voxhelm(self, admin_client, audio, transcript, settings):
        settings.CAST_VOXHELM_API_BASE = ""
        replace_file(audio)
        page = admin_client.get(reverse("castaudio:edit", args=(audio.pk,))).content.decode()
        assert "replace_outdated" not in page
        assert "Keep this transcript" in page

    def test_without_permission_for_the_transcript(self, admin_client, audio, transcript, submit):
        replace_file(audio)
        GroupCollectionPermission.objects.filter(permission__codename="change_transcript").delete()
        page = admin_client.get(reverse("castaudio:edit", args=(audio.pk,))).content.decode()
        assert "replace_outdated" in page
        assert "Keep this transcript" not in page

    def test_no_question_while_a_new_one_is_made(self, admin_client, audio, transcript, submit):
        replace_file(audio)
        generation = TranscriptGeneration.objects.create(audio=audio, task_ref="new")
        url = reverse("castaudio:edit", args=(audio.pk,))
        assert "data-cast-outdated" not in admin_client.get(url).content.decode()
        TranscriptGeneration.objects.filter(pk=generation.pk).update(updated_at=timezone.now() - timedelta(days=2))
        assert "data-cast-outdated" in admin_client.get(url).content.decode()

    @pytest.mark.parametrize("target", ["audio", "episode"])
    def test_one_click_generates_again(
        self, admin_client, episode, audio, transcript, submit, target, django_capture_on_commit_callbacks
    ):
        replace_file(audio)
        since = Transcript.objects.get(pk=transcript.pk).outdated_since.isoformat()
        url = reverse(f"cast-voxhelm:generate_{target}", args=(audio.pk if target == "audio" else episode.pk,))
        with django_capture_on_commit_callbacks(execute=True):
            for _click in range(2):
                response = admin_client.post(f"{url}?next=/cms/somewhere/", {"replace_outdated": since})
                assert (response.status_code, response.url) == (302, "/cms/somewhere/")
        assert submit.call_count == 1
        assert TranscriptGeneration.objects.get(audio=audio).is_active
        assert transcript.podlove_data == OLD

    def test_old_notice_leads_to_the_confirmation(self, admin_client, audio, transcript, submit):
        since = timezone.now().isoformat()
        url = reverse("cast-voxhelm:generate_audio", args=(audio.pk,))
        for _state in ("fits", "outdated later"):
            response = admin_client.post(url, {"replace_outdated": since})
            assert response.status_code == 200
            assert response.context["regeneration_token"]
            replace_file(audio)
        submit.assert_not_called()


class TestEditorApi:
    @pytest.fixture
    def client(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user)
        return api_client

    @pytest.fixture
    def url(self, audio):
        return reverse("cast:api:editor_media_audio_detail", kwargs={"pk": audio.pk})

    def test_answers_say_what_is_outdated(self, client, url, audio, episode, transcript, chapter):
        names = ("transcript_outdated_since", "chaptermarks_outdated_since")
        assert [client.get(url).json()[name] for name in names] == [None, None]

        replace_file(audio, "oga", content=OGG_CONTENT)
        patched = client.patch(url, {"oga": oga_upload("new-cut.oga")}, format="multipart").json()
        assert [patched[name] for name in names] == [None, None]  # the same bytes again

        cache.clear()  # one upload at a time
        upload = SimpleUploadedFile("cut.oga", OGG_CONTENT + b"\x00", content_type="audio/ogg")
        patched = client.patch(url, {"oga": upload}, format="multipart").json()
        assert all(patched[name] for name in names)
        assert {name: client.get(url).json()[name] for name in names} == {name: patched[name] for name in names}
        status = client.get(reverse("cast:api:editor_episode_transcript", kwargs={"pk": episode.pk})).json()
        assert status["transcript"]["outdated_since"] == patched["transcript_outdated_since"]

    def test_marks_that_a_program_sends_fit(self, client, url, audio, transcript, chapter):
        replace_file(audio)
        assert client.patch(url, {"title": "Another title"}, format="json").status_code == 200
        assert marks(audio) == (True, True)
        sent = client.patch(url, {"chaptermarks": audio.chapters_as_text}, format="json").json()
        assert sent["chaptermarks_outdated_since"] is None
        assert marks(audio) == (True, False)

    def test_audio_without_transcript(self, client, url):
        assert client.get(url).json()["transcript_outdated_since"] is None
