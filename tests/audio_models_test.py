from datetime import time, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.files.storage import FileSystemStorage
from django.db import DatabaseError
from wagtail.search.backends import get_search_backend

from cast.media_derivation import save_audio_with_derivations
from cast.models.audio import Audio, ChapterMark, sync_chapter_marks


class TestAudioModel:
    pytestmark = pytest.mark.django_db

    def test_transcript_diarization_mode_defaults_to_inherit(self, user):
        audio = Audio.objects.create(user=user, title="Default mode", duration=None)

        assert audio.transcript_diarization_mode == Audio.TranscriptDiarizationMode.INHERIT

    def test_get_file_formats(self, audio):
        assert audio.file_formats == "m4a"

    def test_get_file_names(self, audio):
        assert "test" in audio.get_audio_file_names()

    def test_get_name(self, audio):
        audio.title = None  # make sure name is provided by file
        assert audio.name == "test"

    def test_get_name_with_title(self, audio):
        title = "foobar"
        audio.title = title
        assert audio.name == title

    def test_audio_str(self, audio):
        audio.title = None  # make sure name is provided by file
        assert f"{audio.pk} - test" == str(audio)

    def test_audio_get_all_paths(self, audio):
        assert "cast_audio/test.m4a" in audio.get_all_paths()

    def test_clean_ffprobe_chaptermarks_skips_malformed_items(self):
        assert Audio.clean_ffprobe_chaptermarks([]) == []
        assert Audio.clean_ffprobe_chaptermarks({"chapters": "not-a-list"}) == []
        assert Audio.clean_ffprobe_chaptermarks(
            {
                "chapters": [
                    "not-a-dict",
                    {"start_time": "1.000000", "tags": {}},
                    {"start_time": "2.000000", "tags": {"title": "Chapter"}},
                ]
            }
        ) == [{"start": "2.000000", "title": "Chapter"}]

    def test_audio_duration(self, audio):
        duration = audio._get_audio_duration(audio.m4a.path)
        assert duration in (timedelta(microseconds=746667), timedelta(microseconds=700000))

    def test_audio_duration_no_match(self, mocker):
        mock_run = mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=b"foobar"))
        with pytest.raises(ValueError):
            Audio._get_audio_duration("https://example.com/test.m4a")
        call_kwargs = mock_run.call_args
        assert call_kwargs.kwargs["timeout"] == 30
        argv = call_kwargs.args[0]
        assert argv[0] == "ffprobe"
        assert "https://example.com/test.m4a" in argv

    def test_audio_create_duration(self, audio):
        duration = "00:01:01.00"
        audio._get_audio_duration = lambda x: duration
        audio.create_duration()
        assert audio.duration == duration

    def test_audio_create_duration_no_duration(self, audio, mocker):
        class Field:
            url = "https://example.com/to.mp3"
            path = "/tmp/to.mp3"

        field = Field()
        get_audio_duration = mocker.patch("cast.models.audio.Audio._get_audio_duration", return_value="duration")
        mocker.patch("cast.models.audio.Audio.uploaded_audio_files", [("mp3", field)])
        audio.create_duration()
        get_audio_duration.assert_called_once_with(field.url)

    @pytest.mark.parametrize("field", [object(), SimpleNamespace(url="/media/synthetic.m4a")])
    def test_audio_create_duration_no_file_field(self, audio, mocker, field):
        get_audio_duration = mocker.patch("cast.models.audio.Audio._get_audio_duration", return_value="duration")
        mocker.patch("cast.models.audio.Audio.uploaded_audio_files", [("mp3", field)])
        audio.create_duration()
        assert get_audio_duration.call_count == 0

    def test_audio_duration_str_none(self, audio):
        """duration_str returns empty string when duration is NULL."""
        audio.duration = None
        assert audio.duration_str == ""

    @pytest.mark.parametrize(
        "duration, expected",
        [
            (timedelta(seconds=0), "0:00:00"),
            (timedelta(minutes=5, seconds=3, microseconds=900000), "0:05:03"),
            (timedelta(hours=23, minutes=59, seconds=59), "23:59:59"),
            (timedelta(hours=25, seconds=3), "25:00:03"),
            (timedelta(days=4, hours=1, minutes=2, seconds=3), "97:02:03"),
        ],
    )
    def test_audio_duration_str(self, audio, duration, expected):
        audio.duration = duration
        assert audio.duration_str == expected

    def test_audio_audio_without_file_fields(self, audio, mocker):
        class Field:  # not a FileField
            foo = "bar"

        field = Field()
        mocker.patch("cast.models.audio.Audio.uploaded_audio_files", [("mp3", field)])
        assert audio.audio == []

    def test_audio_get_chaptermark_data_from_file_https_not_in_url(self, audio, mocker):
        class RunReturn:
            stdout = '{"foo": "bar"}'

        class Field:
            url = "https://example.com/to.mp3"
            path = "/tmp/to.mp3"

        field = Field()
        mocker.patch("cast.models.audio.getattr", return_value=field)
        run = mocker.patch("cast.models.audio.run_media_probe", return_value=RunReturn())
        mocker.patch("cast.models.audio.Audio.clean_ffprobe_chaptermarks")
        _ = audio.get_chaptermark_data_from_file("mp3")
        command = run.call_args[0][0]
        assert field.url == command[command.index("-i") + 1]

    def test_get_episode_url_from_audio(self, episode):
        audio = episode.podcast_audio

        # happy path - audio has episode and episode_id is set
        audio.set_episode_id(episode.pk)
        assert "http" in audio.episode_url

        # happy path - audio is only used by one episode
        del audio._episode_id
        assert "http" in audio.episode_url

        # sad path - audio is not used by any episode
        episode.unpublish()
        episode.podcast_audio = None
        episode.save()
        assert audio.episode_url is None

    def test_get_episode_url_from_audio_with_multiple_episodes(self, episode, podcast_episode_with_same_audio):
        audio = episode.podcast_audio

        # sad path - audio is used by multiple episodes
        assert audio.episode_url is None

        # happy path - audio is used by multiple episodes but episode_id is set
        audio.set_episode_id(episode.pk)
        assert audio.episode_url == episode.full_url

        audio.set_episode_id(podcast_episode_with_same_audio.pk)
        assert audio.episode_url == podcast_episode_with_same_audio.full_url

    def test_audio_get_chaptermark_data_from_file_empty_on_value_error(self, audio):
        assert audio.get_chaptermark_data_from_file("mp3") == []

    def test_audio_test_clean_ffprobe_chaptermarks(self):
        ffprobe_chaptermarks = {
            "chapters": [
                {
                    "id": 0,
                    "time_base": "1/1000",
                    "start": 0,
                    "start_time": "0.000000",
                    "end": 155343,
                    "end_time": "155.343000",
                    # chapter marks with empty title should be filtered
                    "tags": {"title": ""},
                },
                {
                    "id": 1,
                    "time_base": "1/1000",
                    "start": 155343,
                    "start_time": "155.343000",
                    "end": 617117,
                    "end_time": "617.117000",
                    "tags": {"title": "News aus der Szene"},
                },
                {
                    "id": 2,
                    "time_base": "1/1000",
                    "start": 617117,
                    "start_time": "617.117000",
                    "end": 1266062,
                    "end_time": "1266.062000",
                    "tags": {"title": "Django Async"},
                },
            ]
        }
        cleaned_chaptermarks = Audio.clean_ffprobe_chaptermarks(ffprobe_chaptermarks)
        assert len(cleaned_chaptermarks) == 2
        assert cleaned_chaptermarks == [
            {"start": "155.343000", "title": "News aus der Szene"},
            {"start": "617.117000", "title": "Django Async"},
        ]

    def test_chapters_as_text_chaptermarks_not_empty(self, audio):
        ChapterMark.objects.create(
            audio=audio,
            start="00:00:00",
            title="Intro",
            link="https://example.test/link",
            image="https://example.test/image",
        )
        assert audio.chapters_as_text == "00:00:00 Intro"

    def test_write_audio_file_size_to_cache(self, audio):
        expected_size = audio.m4a.size
        audio.size_to_metadata()
        assert audio.data["size"]["m4a"] == expected_size

    def test_missing_audio_file_size_is_not_cached(self, audio, mocker):
        mocker.patch.object(audio.m4a.storage, "size", side_effect=FileNotFoundError)

        audio.size_to_metadata()

        assert "m4a" not in audio.data["size"]

    def test_refresh_file_size_cache_retires_missing_and_cleared_files(self, audio, mocker):
        Audio.objects.filter(pk=audio.pk).update(
            data={"size": {"m4a": 1, "mp3": 2}, "size_file_names": {"m4a": audio.m4a.name, "mp3": "gone.mp3"}}
        )
        mocker.patch.object(audio.m4a.storage, "size", side_effect=FileNotFoundError)

        assert audio.refresh_file_size_cache() is True

        audio.refresh_from_db()
        assert audio.data == {"size": {}, "size_file_names": {}}

    def test_refresh_file_size_cache_skips_write_when_unchanged(self, audio):
        audio.refresh_file_size_cache()
        modified = Audio.objects.get(pk=audio.pk).modified

        assert audio.refresh_file_size_cache(using="default") is False
        assert Audio.objects.get(pk=audio.pk).modified == modified

    def test_refresh_file_size_cache_repairs_null_size_maps(self, audio):
        Audio.objects.filter(pk=audio.pk).update(data={"size": None, "size_file_names": None, "keep": 1})

        assert audio.refresh_file_size_cache() is True

        audio.refresh_from_db()
        assert audio.data["keep"] == 1
        assert audio.data["size_file_names"] == {"m4a": audio.m4a.name}
        assert audio.data["size"] == {"m4a": audio.m4a.size}

    def test_refresh_file_size_cache_replaces_non_object_metadata(self, audio):
        Audio.objects.filter(pk=audio.pk).update(data=["legacy"])

        audio.refresh_file_size_cache()

        audio.refresh_from_db()
        assert audio.data == {"size": {"m4a": audio.m4a.size}, "size_file_names": {"m4a": audio.m4a.name}}

    def test_refresh_file_size_cache_rejects_deleted_audio(self, audio):
        stale = Audio.objects.get(pk=audio.pk)
        Audio.objects.filter(pk=audio.pk).delete()

        with pytest.raises(Audio.DoesNotExist):
            stale.refresh_file_size_cache()

    def test_read_audio_file_size_from_cache(self, audio):
        # when size is not in cache, it should be read from file
        expected_file_size = audio.m4a.size
        audio.data = {}
        assert audio.get_file_size("m4a") == expected_file_size

        # when size is in cache, it should be read from cache
        expected_cache_size = 123
        audio.data = {"size": {"m4a": expected_cache_size}, "size_file_names": {"m4a": audio.m4a.name}}
        assert audio.get_file_size("m4a") == expected_cache_size

        # when file field is null, return 0
        audio.mp3 = None
        assert audio.get_file_size("mp3") == 0

    def test_valid_zero_cached_size_skips_storage(self, audio, mocker):
        audio.data = {"size": {"m4a": 0}, "size_file_names": {"m4a": audio.m4a.name}}
        storage_size = mocker.spy(FileSystemStorage, "size")

        assert audio.get_file_size("m4a") == 0
        storage_size.assert_not_called()

    def test_unbound_cached_size_heals_after_one_storage_read(self, audio, mocker, django_capture_on_commit_callbacks):
        # Sizes cached before 0.2.68 carry no file name and used to cost one
        # storage request (an S3 HEAD) per feed item on every render.
        expected_size = audio.m4a.size
        Audio.objects.filter(pk=audio.pk).update(data={"size": {"m4a": 1}, "other": "kept"})
        storage_size = mocker.spy(FileSystemStorage, "size")

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            assert Audio.objects.get(pk=audio.pk).get_file_size("m4a") == expected_size
        assert len(callbacks) == 1
        assert storage_size.call_count == 1

        stored = Audio.objects.get(pk=audio.pk)
        assert stored.data == {
            "size": {"m4a": expected_size},
            "size_file_names": {"m4a": audio.m4a.name},
            "other": "kept",
        }
        assert stored.get_file_size("m4a") == expected_size
        assert storage_size.call_count == 1

    def test_remembered_size_waits_for_the_commit(self, audio, django_capture_on_commit_callbacks):
        Audio.objects.filter(pk=audio.pk).update(data={})
        reader = Audio.objects.get(pk=audio.pk)

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            reader.get_file_size("m4a")

        assert len(callbacks) == 1
        assert Audio.objects.get(pk=audio.pk).data == {}

    def test_remembered_size_skips_a_replaced_file(self, audio, django_capture_on_commit_callbacks):
        stale = Audio.objects.get(pk=audio.pk)
        stale.data = {}
        Audio.objects.filter(pk=audio.pk).update(m4a="cast_audio/replacement.m4a", data={})

        with django_capture_on_commit_callbacks(execute=True):
            stale._remember_file_size("m4a", audio.m4a.name, 42)

        assert Audio.objects.get(pk=audio.pk).data == {}
        assert stale.data == {"size": {"m4a": 42}, "size_file_names": {"m4a": audio.m4a.name}}

    def test_remembered_size_keeps_a_size_derivation_stored_meanwhile(self, audio, django_capture_on_commit_callbacks):
        derived = {"size": {"m4a": 5}, "size_file_names": {"m4a": audio.m4a.name}, "other": "kept"}
        Audio.objects.filter(pk=audio.pk).update(data=derived)
        stale = Audio.objects.get(pk=audio.pk)
        stale.data = {}

        with django_capture_on_commit_callbacks(execute=True):
            stale._remember_file_size("m4a", audio.m4a.name, 42)

        assert Audio.objects.get(pk=audio.pk).data == derived

    def test_uncommitted_upload_size_is_not_cached(self, audio, m4a_audio, django_capture_on_commit_callbacks):
        reader = Audio.objects.get(pk=audio.pk)
        reader.data = {}
        reader.m4a = m4a_audio  # a pending upload, not yet in storage

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            assert reader.get_file_size("m4a") == m4a_audio.size

        assert callbacks == []
        assert reader.data == {}

    def test_unsaved_audio_caches_its_size_only_in_memory(self, audio, django_capture_on_commit_callbacks):
        unsaved = Audio(user=audio.user, m4a=audio.m4a.name)

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            assert unsaved.get_file_size("m4a") == audio.m4a.size

        assert callbacks == []
        assert unsaved.data["size_file_names"] == {"m4a": audio.m4a.name}

    def test_remember_file_size_survives_a_database_error(self, audio, mocker, django_capture_on_commit_callbacks):
        mocker.patch("django.db.models.query.QuerySet.update", side_effect=DatabaseError("read-only"))
        audio.data = {}

        with django_capture_on_commit_callbacks(execute=True):
            assert audio.get_file_size("m4a") == audio.m4a.size

        assert audio.data["size_file_names"] == {"m4a": audio.m4a.name}

    def test_remembered_size_skips_a_row_saved_meanwhile(self, audio, django_capture_on_commit_callbacks):
        # Derivation saves the row (new ``modified``) and may have cleared the size
        # because the file vanished; a stale read must not write the old size back.
        stale = Audio.objects.get(pk=audio.pk)
        stale.data = {}
        current = Audio.objects.get(pk=audio.pk)
        current.data = {}
        current.save()
        assert current.modified != stale.modified

        with django_capture_on_commit_callbacks(execute=True):
            stale._remember_file_size("m4a", audio.m4a.name, 42)

        assert Audio.objects.get(pk=audio.pk).data == {}

    def test_remembered_sizes_of_one_instance_share_its_revision(self, audio, django_capture_on_commit_callbacks):
        Audio.objects.filter(pk=audio.pk).update(data={})
        reader = Audio.objects.get(pk=audio.pk)

        with django_capture_on_commit_callbacks(execute=True):
            reader._remember_file_size("m4a", audio.m4a.name, 42)
            reader._remember_file_size("m4a", audio.m4a.name, 43)

        # The first write does not bump ``modified``; the second sees a bound size.
        assert Audio.objects.get(pk=audio.pk).data["size"] == {"m4a": 42}

    def test_pending_upload_ignores_a_cached_size_with_the_same_name(self, audio, m4a_audio, mocker):
        reader = Audio.objects.get(pk=audio.pk)
        reader.m4a = m4a_audio  # a pending upload, not yet in storage
        reader.data = {"size": {"m4a": 1}, "size_file_names": {"m4a": reader.m4a.name}}
        remember = mocker.spy(Audio, "_remember_file_size")

        assert reader.get_file_size("m4a") == m4a_audio.size
        assert remember.call_count == 0

    def test_pending_upload_without_readable_size_reports_zero(self, audio, m4a_audio, mocker):
        reader = Audio.objects.get(pk=audio.pk)
        reader.m4a = m4a_audio
        mocker.patch.object(type(reader.m4a), "size", new_callable=mocker.PropertyMock, side_effect=OSError)

        assert reader.get_file_size("m4a") == 0

    def test_remembered_size_is_not_redirected_to_another_database(
        self, audio, mocker, django_capture_on_commit_callbacks
    ):
        # An audio read from a replica (write router points elsewhere) is not healed.
        Audio.objects.filter(pk=audio.pk).update(data={})
        reader = Audio.objects.get(pk=audio.pk)
        mocker.patch("django.db.router.db_for_write", return_value="elsewhere")

        with django_capture_on_commit_callbacks(using=reader._state.db, execute=True) as callbacks:
            reader._remember_file_size("m4a", audio.m4a.name, 42)

        assert callbacks == []
        assert Audio.objects.get(pk=audio.pk).data == {}

    def test_remembered_size_does_not_wait_for_a_locked_row(self, audio, mocker, django_capture_on_commit_callbacks):
        Audio.objects.filter(pk=audio.pk).update(data={})
        reader = Audio.objects.get(pk=audio.pk)
        select_for_update = mocker.spy(type(Audio.objects.all()), "select_for_update")

        with django_capture_on_commit_callbacks(execute=True):
            reader._remember_file_size("m4a", audio.m4a.name, 42)

        assert select_for_update.call_args.kwargs == {"skip_locked": True}

    def test_remembered_size_is_skipped_under_manual_transactions(self, audio, mocker):
        # on_commit() raises outside an atomic block when autocommit is off.
        connection = SimpleNamespace(in_atomic_block=False, get_autocommit=lambda: False)
        mocker.patch("cast.models.audio.transaction.get_connection", return_value=connection)
        on_commit = mocker.patch("cast.models.audio.transaction.on_commit")
        reader = Audio.objects.get(pk=audio.pk)
        reader.data = {}

        assert reader.get_file_size("m4a") == audio.m4a.size

        on_commit.assert_not_called()
        assert reader.data["size_file_names"] == {"m4a": audio.m4a.name}

    def test_save_without_cache_file_sizes(self, audio, mocker):
        mocker.patch("cast.models.audio.TimeStampedModel.save")
        audio.data = expected_data = {}
        audio.save(duration=False, cache_file_sizes=False)
        assert audio.data == expected_data

    def test_save_is_atomic_when_enrichment_fails(self, user, m4a_audio, mocker):
        title = f"atomic-rollback-{uuid4()}"
        audio = Audio(user=user, m4a=m4a_audio, title=title, duration=timedelta(seconds=1))
        mocker.patch.object(audio, "size_to_metadata", side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            save_audio_with_derivations(audio)

        assert Audio.objects.filter(title=title).count() == 0

    def test_save_uses_two_base_saves_when_duration_and_sizes_are_generated(self, audio, mocker):
        base_save = mocker.patch("cast.models.audio.TimeStampedModel.save")
        mocker.patch.object(
            audio, "create_duration", side_effect=lambda: setattr(audio, "duration", timedelta(seconds=1))
        )
        mocker.patch.object(audio, "size_to_metadata")
        audio.duration = None

        save_audio_with_derivations(audio)

        assert base_save.call_count == 2

    def test_save_populates_duration_and_file_size_metadata(self, user, m4a_audio, mocker):
        expected_duration = timedelta(seconds=2, microseconds=500000)
        mocker.patch("cast.models.audio.Audio._get_audio_duration", return_value=expected_duration)

        audio = Audio(user=user, m4a=m4a_audio, title="duration-and-size")
        save_audio_with_derivations(audio)
        audio.refresh_from_db()

        assert audio.duration == expected_duration
        assert audio.data["size"]["m4a"] == m4a_audio.size

    def test_save_passes_using_to_follow_up_update_save(self, audio, mocker):
        base_save = mocker.patch("cast.models.audio.TimeStampedModel.save")
        mocker.patch.object(
            audio, "create_duration", side_effect=lambda: setattr(audio, "duration", timedelta(seconds=1))
        )
        mocker.patch.object(audio, "size_to_metadata")
        audio.duration = None

        save_audio_with_derivations(audio, using="default")

        assert base_save.call_count == 2
        assert base_save.call_args.kwargs["using"] == "default"

    def test_save_skips_enrichment_save_when_nothing_changes(self, audio, mocker):
        base_save = mocker.patch("cast.models.audio.TimeStampedModel.save")
        audio.duration = timedelta(seconds=1)
        audio.data = {"size": {"m4a": audio.m4a.size}, "size_file_names": {"m4a": audio.m4a.name}}

        save_audio_with_derivations(audio)

        assert base_save.call_count == 1

    def test_save_does_not_update_duration_when_create_duration_returns_none(self, audio, mocker):
        base_save = mocker.patch("cast.models.audio.TimeStampedModel.save")
        mocker.patch.object(audio, "create_duration", return_value=None)
        mocker.patch.object(audio, "size_to_metadata", side_effect=lambda: audio.data.update({"size": {"m4a": 1}}))
        audio.duration = None

        save_audio_with_derivations(audio)

        assert base_save.call_count == 2
        assert "duration" not in base_save.call_args.kwargs["update_fields"]


class TestChapterMarkModel:
    pytestmark = pytest.mark.django_db

    def test_chaptermark_original_line(self, chaptermarks):
        chaptermark = chaptermarks[0]
        assert chaptermark.original_line == "00:01:01.234 introduction  "

    def test_chaptermark_original_line_link(self, chaptermarks):
        link = "https://foobar.com"
        chaptermark = chaptermarks[0]
        chaptermark.link = link
        assert chaptermark.original_line == f"00:01:01.234 introduction {link} "

    def test_chaptermark_original_line_image(self, chaptermarks):
        image = "https://foobar.com/blub.jpg"
        chaptermark = chaptermarks[0]
        chaptermark.image = image
        assert chaptermark.original_line == f"00:01:01.234 introduction  {image}"


def start_strings_to_chaptermarks(audio, start_strings):
    chaptermarks = []
    for start_string in start_strings:
        cm = ChapterMark(audio=audio, start=start_string, title="foobar")
        cm.full_clean()  # convert string to datetime.time
        chaptermarks.append(cm)
    return chaptermarks


def chaptermarks_are_equal(actual, expected):
    if len(actual) != len(expected):
        return False
    attributes_to_compare = ["start", "title"]
    for a, b in zip(actual, expected):
        for attr in attributes_to_compare:
            if getattr(a, attr) != getattr(b, attr):
                return False
    return True


@pytest.mark.parametrize(
    "from_database, from_cms, expected_to_add, expected_to_update, expected_to_remove",
    [
        # from_database, from_cms, expected_to_add, expected_to_update, expected_to_remove
        ([], [], [], [], []),
        ([], ["0:0"], ["0:0"], [], []),  # add chaptermark
        (["0:0"], ["0:0"], [], [], []),  # update chaptermark -> empty because equal
        (["0:0"], [], [], [], ["0:0"]),  # remove chaptermark
        # add, update and remove together
        (["0:0", "0:2"], ["0:0", "0:1"], ["0:1"], [], ["0:2"]),
    ],
)
@pytest.mark.django_db
def test_sync_chapter_marks(from_database, from_cms, expected_to_add, expected_to_update, expected_to_remove, audio):
    args = []
    for start_string_list in [from_database, from_cms, expected_to_add, expected_to_update, expected_to_remove]:
        args.append(start_strings_to_chaptermarks(audio, start_string_list))
    from_database, from_cms, expected_to_add, expected_to_update, expected_to_remove = args
    actual_to_add, actual_to_update, actual_to_remove = sync_chapter_marks(from_database, from_cms)
    for actual, expected in zip(
        [actual_to_add, actual_to_update, actual_to_remove], [expected_to_add, expected_to_update, expected_to_remove]
    ):
        assert chaptermarks_are_equal(actual, expected)


@pytest.mark.django_db
def test_sync_chapter_marks_update_changed_chaptermarks(audio):
    cm1 = ChapterMark(audio=audio, start="0:0", title="foobar")
    cm1.full_clean()
    cm2 = ChapterMark(audio=audio, start="0:0", title="changed")
    cm2.full_clean()
    actual_to_add, actual_to_update, actual_to_remove = sync_chapter_marks([cm1], [cm2])
    assert len(actual_to_update) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["link", "image"])
@pytest.mark.parametrize("value", ["https://example.test/edited", "", None])
def test_chapter_sync_editorial_fields(audio, field, value):
    old = ChapterMark.objects.create(audio=audio, start=time(0), title="Intro", **{field: "https://example.test/old"})
    incoming = ChapterMark(audio=audio, start=old.start, title=old.title, **{field: value})
    ChapterMark.objects.sync_chaptermarks(audio, [incoming])
    old.refresh_from_db()
    assert getattr(old, field) == value
    assert audio.chaptermarks.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["", None])
def test_chapter_sync_unchanged_marker_is_not_saved(audio, mocker, blank):
    old = ChapterMark.objects.create(audio=audio, start=time(0), title="Intro", link=None, image="")
    incoming = ChapterMark(audio=audio, start=old.start, title=old.title, link=blank, image=blank)
    save = mocker.spy(ChapterMark, "save")
    ChapterMark.objects.sync_chaptermarks(audio, [incoming])
    save.assert_not_called()
    assert audio.chaptermarks.get().pk == old.pk


@pytest.mark.django_db(transaction=True)
def test_chapter_sync_rolls_back_second_save(chapter_audio, monkeypatch):
    audio = chapter_audio
    old = ChapterMark.objects.create(audio=audio, start="00:00:00", title="Original")
    ChapterMark.objects.create(audio=audio, start="00:02:00", title="Keep on failure")
    before = list(audio.chaptermarks.order_by("start").values())
    incoming = [
        ChapterMark(audio=audio, start="00:00:00", title="Edit"),
        ChapterMark(audio=audio, start="00:01:00", title="New"),
    ]
    original_save = ChapterMark.save
    calls = []

    def fail_second(self, *args, **kwargs):
        calls.append(self.title)
        if len(calls) == 2:
            raise RuntimeError("synthetic second-save failure")
        original_save(self, *args, **kwargs)

    monkeypatch.setattr(ChapterMark, "save", fail_second)
    with pytest.raises(RuntimeError, match="second-save"):
        ChapterMark.objects.sync_chaptermarks(audio, incoming)
    assert len(calls) == 2
    assert list(audio.chaptermarks.order_by("start").values()) == before
    assert audio.chaptermarks.get(pk=old.pk).title == "Original"


@pytest.mark.django_db(transaction=True)
def test_chapter_sync_retry_after_rollback_keeps_unrelated_rows(chapter_audio, monkeypatch):
    audio = chapter_audio
    other = Audio.objects.create(user=audio.user, title="Other")
    incoming = [
        ChapterMark(audio=audio, start="00:00:00", title="First", link="https://example.test/first"),
        ChapterMark(audio=audio, start="00:01:00", title="Second"),
    ]
    original_save = ChapterMark.save
    fail = {"title": "Second"}

    def fail_second(self, *args, **kwargs):
        if self.title == fail["title"]:
            raise RuntimeError("synthetic second-save failure")
        original_save(self, *args, **kwargs)

    monkeypatch.setattr(ChapterMark, "save", fail_second)
    with pytest.raises(RuntimeError, match="second-save"):
        ChapterMark.objects.sync_chaptermarks(audio, incoming)
    assert not audio.chaptermarks.exists()
    assert [(cm.pk, cm.start) for cm in incoming] == [(None, "00:00:00"), (None, "00:01:00")]

    unrelated = ChapterMark.objects.create(audio=other, start="00:00:00", title="Unrelated")
    fail["title"] = None
    ChapterMark.objects.sync_chaptermarks(audio, incoming, update_urls=False)

    assert list(audio.chaptermarks.order_by("start").values_list("title", "link")) == [
        ("First", "https://example.test/first"),
        ("Second", None),
    ]
    unrelated.refresh_from_db()
    assert (unrelated.audio_id, unrelated.title) == (other.pk, "Unrelated")
    assert [cm.pk for cm in incoming] == [None, None]


@pytest.mark.django_db
def test_chapter_sync_does_not_copy_stored_urls_onto_inputs(audio):
    old = ChapterMark.objects.create(audio=audio, start=time(0), title="Intro", link="https://example.test/kept")
    incoming = ChapterMark(audio=audio, start="00:00:00", title="Renamed", link=None)

    ChapterMark.objects.sync_chaptermarks(audio, [incoming], update_urls=False)

    old.refresh_from_db()
    assert (old.title, old.link) == ("Renamed", "https://example.test/kept")
    assert (incoming.pk, incoming.start, incoming.link) == (None, "00:00:00", None)


@pytest.mark.django_db(transaction=True)
def test_chapter_sync_rejects_duplicate_normalized_starts(chapter_audio):
    audio = chapter_audio
    ChapterMark.objects.create(audio=audio, start="00:02:00", title="Keep")
    before = list(audio.chaptermarks.values())
    with pytest.raises(ValueError, match="Duplicate chapter start"):
        ChapterMark.objects.sync_chaptermarks(
            audio,
            [ChapterMark(audio=audio, start=start, title=str(i)) for i, start in enumerate(["0:0", time(0)])],
        )
    assert list(audio.chaptermarks.values()) == before


@pytest.mark.django_db
def test_chapter_sync_rejects_other_audio(audio):
    other = Audio.objects.create(user=audio.user, title="Other")
    with pytest.raises(ValueError, match="belong"):
        ChapterMark.objects.sync_chaptermarks(audio, [ChapterMark(audio=other, start="00:00", title="Wrong")])
    assert not other.chaptermarks.exists()


@pytest.mark.django_db
def test_chapter_sync_requires_existing_audio(audio):
    audio.pk = 999999
    with pytest.raises(Audio.DoesNotExist):
        ChapterMark.objects.sync_chaptermarks(audio, [])


@pytest.mark.django_db(transaction=True)
def test_chapter_sync_serializes_replacements(chapter_audio, monkeypatch):
    audio = chapter_audio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    from cast.models import audio as audio_module

    first_read = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    second_read = threading.Event()
    original_sync = audio_module.sync_chapter_marks

    def pause_sync(existing, incoming):
        if incoming[0].title == "First":
            first_read.set()
            assert release.wait(10)
        else:
            second_read.set()
        return original_sync(existing, incoming)

    monkeypatch.setattr(audio_module, "sync_chapter_marks", pause_sync)

    def replace(title, start):
        close_old_connections()
        try:
            if title == "Second":
                second_started.set()
            ChapterMark.objects.sync_chaptermarks(audio, [ChapterMark(audio=audio, start=start, title=title)])
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(replace, "First", "00:00:00")
        try:
            assert first_read.wait(10)
            second = pool.submit(replace, "Second", "00:01:00")
            assert second_started.wait(10)
            assert not second_read.wait(0.2), "Second replacement read an uncommitted chapter set"
        finally:
            release.set()
        first.result(timeout=20)
        second.result(timeout=20)
    assert list(audio.chaptermarks.values_list("title", flat=True)) == ["Second"]


@pytest.fixture
def chapter_audio(transactional_db, user):
    from wagtail.models import Collection

    collection = Collection.get_first_root_node() or Collection.add_root(instance=Collection(name="Root"))
    return Audio.objects.create(user=user, collection=collection, title="Synthetic chapters")


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (b"12.5", timedelta(seconds=12, microseconds=500000)),
        (b"12.050", timedelta(seconds=12, microseconds=50000)),
        (b"1.000005", timedelta(seconds=1, microseconds=5)),
        (b"1.123456", timedelta(seconds=1, microseconds=123456)),
        (b"1.1234565", timedelta(seconds=1, microseconds=123456)),
        (b"1.1234575", timedelta(seconds=1, microseconds=123458)),
        (b"0.9999999", timedelta(seconds=1)),
        (b"9223372036854.775807", timedelta(microseconds=2**63 - 1)),
    ],
)
def test_probe_decimal_duration(output, expected, mocker):
    mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=output))
    assert Audio._get_audio_duration("synthetic.m4a") == expected


@pytest.mark.django_db
@pytest.mark.parametrize("output", [b"NaN", b"Infinity", b"-1.5", b"bad", b"999999999999999999.0", b"\xff"])
def test_invalid_duration_uses_probe_error(output, audio, mocker):
    from cast.models.audio import AudioDurationProbeError

    mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=output))
    with pytest.raises(AudioDurationProbeError):
        audio.create_duration()


@pytest.mark.django_db
@pytest.mark.parametrize("output", [b"1.5", b"9223372036854.775807"])
def test_decimal_duration_saved_through_derivation(audio, mocker, output):
    mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=output))
    audio.duration = None
    save_audio_with_derivations(audio)
    audio.refresh_from_db()
    assert audio.duration == (
        timedelta(seconds=1, microseconds=500000) if output == b"1.5" else timedelta(microseconds=2**63 - 1)
    )


@pytest.fixture
def url_only_audio_storage(mocker):
    from django.core.files.storage import Storage

    class URLOnlyStorage(Storage):
        def __init__(self):
            self.files = {}

        def _save(self, name, content):
            self.files[name] = content.read()
            return name

        def exists(self, name):
            return name in self.files

        def size(self, name):
            return len(self.files[name])

        def url(self, name):
            return f"https://media.example/{name}"

    storage = URLOnlyStorage()
    mocker.patch.object(Audio._meta.get_field("m4a"), "storage", storage)
    return storage


@pytest.mark.django_db
def test_duration_persists_for_upload_to_url_only_storage(user, m4a_audio, url_only_audio_storage, mocker):
    audio = Audio(user=user, title="Synthetic remote audio", m4a=m4a_audio)
    probe = mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=b"1.250000"))
    url = mocker.spy(url_only_audio_storage, "url")
    path = mocker.spy(url_only_audio_storage, "path")

    save_audio_with_derivations(audio)

    audio.refresh_from_db()
    assert audio.duration == timedelta(seconds=1, milliseconds=250)
    assert probe.call_args.args[0][-1] == f"https://media.example/{audio.m4a.name}"
    url.assert_called_once_with(audio.m4a.name)
    path.assert_not_called()


@pytest.mark.django_db
def test_chapter_probe_recognizes_uppercase_https_without_local_path(url_only_audio_storage, mocker):
    audio = Audio(m4a="synthetic.m4a")
    mocker.patch.object(url_only_audio_storage, "url", return_value="HTTPS://media.example/synthetic.m4a")
    probe = mocker.patch("cast.models.audio.run_media_probe", return_value=mocker.Mock(stdout=b'{"chapters": []}'))

    assert audio.get_chaptermark_data_from_file("m4a") == []
    command = probe.call_args.args[0]
    assert command[command.index("-i") + 1] == "HTTPS://media.example/synthetic.m4a"


@pytest.mark.django_db
def test_duration_skips_storage_without_http_url_or_local_path(audio, mocker, url_only_audio_storage):
    local_file = audio.m4a
    audio.duration = None
    mocker.patch.object(url_only_audio_storage, "url", return_value="http-assets/synthetic.m4a")
    missing_path = Audio(m4a="synthetic.m4a").m4a
    assert missing_path.storage is url_only_audio_storage
    mocker.patch("cast.models.audio.Audio.uploaded_audio_files", [("mp3", missing_path), ("m4a", local_file)])
    probe = mocker.patch.object(Audio, "_get_audio_duration", return_value=timedelta(seconds=1))

    audio.create_duration()

    assert audio.duration == timedelta(seconds=1)
    probe.assert_called_once_with(local_file.path)


@pytest.mark.django_db
def test_invalid_storage_size_is_not_remembered(audio, mocker, django_capture_on_commit_callbacks):
    Audio.objects.filter(pk=audio.pk).update(data={})
    audio.refresh_from_db()
    mocker.patch.object(audio.m4a.storage, "size", return_value=True)

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert audio.get_file_size("m4a") == 0

    assert callbacks == []
    audio.refresh_from_db()
    assert audio.data == {}


@pytest.mark.django_db
def test_audio_search_finds_title_subtitle_and_tags(audio):
    audio.title, audio.subtitle = "lighthouse", "harbour"
    audio.save()
    audio.tags.add("interview")
    backend = get_search_backend()
    backend.add(audio)
    for query in ("lighthouse", "harbour", "interview"):
        assert list(backend.search(query, Audio)) == [audio]
    assert list(backend.search("unrelated", Audio)) == []
