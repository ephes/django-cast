import io
import json
import subprocess
from datetime import time
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.defaultfilters import filesizeformat
from wagtail.models import Collection, GroupCollectionPermission

from cast.forms import AudioForm, ChapterMarkForm, FFProbeStartField, TranscriptForm, get_video_form
from cast.models import Audio, ChapterMark, Transcript, Video
from cast.transcripts import parsing
from tests.factories import UserFactory


def _add_collection_permissions(user, model, collections):
    group = Group.objects.create(name=f"{model.__name__}-group-{user.pk}")
    content_type = ContentType.objects.get_for_model(model)
    permission = Permission.objects.get(content_type=content_type, codename=f"add_{model._meta.model_name}")
    for collection in collections:
        GroupCollectionPermission.objects.create(group=group, collection=collection, permission=permission)
    user.groups.add(group)


def _create_test_collections():
    root = Collection.get_first_root_node()
    assert root is not None
    permitted_one = root.add_child(instance=Collection(name="Permitted One"))
    permitted_two = root.add_child(instance=Collection(name="Permitted Two"))
    forbidden = root.add_child(instance=Collection(name="Forbidden"))
    return permitted_one, permitted_two, forbidden


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "form_factory"),
    [
        (Audio, lambda user: AudioForm(user=user)),
        (Transcript, lambda user: TranscriptForm(user=user)),
        (Video, lambda user: get_video_form()(user=user)),
    ],
)
def test_collection_choices_are_limited_to_user_permissions(model, form_factory, user):
    permitted_one, permitted_two, forbidden = _create_test_collections()
    _add_collection_permissions(user, model, [permitted_one, permitted_two])

    form = form_factory(user)

    assert "collection" in form.fields
    collection_ids = set(form.fields["collection"].queryset.values_list("id", flat=True))
    assert collection_ids == {permitted_one.id, permitted_two.id}
    assert forbidden.id not in collection_ids


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "form_factory"),
    [
        (Audio, lambda user: AudioForm(user=user)),
        (Transcript, lambda user: TranscriptForm(user=user)),
        (Video, lambda user: get_video_form()(user=user)),
    ],
)
def test_superuser_has_access_to_all_collections(model, form_factory):
    permitted_one, permitted_two, forbidden = _create_test_collections()
    user = UserFactory(is_superuser=True, is_staff=True)

    form = form_factory(user)

    assert "collection" in form.fields
    collection_ids = set(form.fields["collection"].queryset.values_list("id", flat=True))
    assert {permitted_one.id, permitted_two.id, forbidden.id}.issubset(collection_ids)


class TestChapterMarkForm:
    pytestmark = pytest.mark.django_db

    def test_add_chapter_mark_form(self, audio):
        row = {"audio": audio.pk, "start": "01:01:01.123", "title": "foo bar baz"}
        form = ChapterMarkForm(row)
        assert form.is_valid()

    def test_add_chapter_mark_form_invalid_url(self, audio):
        row = {
            "audio": audio.pk,
            "start": "01:01:01.123",
            "title": "foo bar baz",
            "link": "foobar",
        }
        form = ChapterMarkForm(row)
        assert not form.is_valid()


class TestAudioForm:
    pytestmark = pytest.mark.django_db

    def test_chaptermarks_not_set(self):
        form = AudioForm({})
        assert form.is_valid()
        assert form.cleaned_data["chaptermarks"] == []
        assert form.cleaned_data["transcript_diarization_mode"] == Audio.TranscriptDiarizationMode.INHERIT

    def test_transcript_diarization_mode_field_is_editable(self):
        form = AudioForm({"transcript_diarization_mode": Audio.TranscriptDiarizationMode.DISABLED})

        assert form.is_valid()
        assert form.cleaned_data["transcript_diarization_mode"] == Audio.TranscriptDiarizationMode.DISABLED
        assert "shared by multiple episodes" in form.fields["transcript_diarization_mode"].help_text

    def test_chaptermarks_empty(self):
        form = AudioForm({"chaptermarks": ""})
        assert form.is_valid()
        assert form.cleaned_data["chaptermarks"] == []

    def test_ffprobe_start_field_delegates_empty_and_time_values(self):
        field = FFProbeStartField(required=False)

        assert field.to_python(None) is None
        assert field.to_python(time(1, 2, 3)) == time(1, 2, 3)

    @pytest.mark.parametrize("blank", ["", " ", "\t"])
    def test_chaptermarks_skips_blank_lines_of_browsers(self, blank):
        form = AudioForm({"chaptermarks": f"00:00:00 First\r\n{blank}\r\n00:05:30 Second\r\n"})
        assert form.is_valid(), form.errors
        assert [mark.title for mark in form.cleaned_data["chaptermarks"]] == ["First", "Second"]

    def test_chaptermarks_do_not_count_blank_lines(self):
        lines = [f"00:{number // 60:02d}:{number % 60:02d} Chapter" for number in range(1000)]
        form = AudioForm({"chaptermarks": "\r\n\r\n".join(lines)})
        assert form.is_valid(), form.errors
        assert len(form.cleaned_data["chaptermarks"]) == 1000

    def test_chaptermarks_help_names_the_format(self):
        assert "hours, minutes and seconds: 00:05:30" in str(AudioForm().fields["chaptermarks"].help_text)

    def test_chaptermarks_invalid_line(self):
        broken_line = "00:12:24.409Dokumentation"
        chaptermarks = "\n".join(
            [
                "00:00:28.433 News aus der Szene",
                "00:02:40.964 Packaging",
                broken_line,
            ]
        )
        form = AudioForm({"chaptermarks": chaptermarks})
        assert form.is_valid() is False
        assert broken_line in form.errors["chaptermarks"][0]

    def test_chaptermarks_invalid_start(self):
        invalid_start = "invalid Dokumentation"
        chaptermarks = "\n".join(
            [
                "00:00:28.433 News aus der Szene",
                "00:02:40.964 Packaging",
                invalid_start,
            ]
        )
        form = AudioForm({"chaptermarks": chaptermarks})
        assert form.is_valid() is False
        assert invalid_start in form.errors["chaptermarks"][0]

    def test_chaptermarks_happy_path(self, user):
        expected_first_title = "News aus der Szene"
        chaptermarks = "\n".join(
            [
                f"00:00:28.433 {expected_first_title}",
                "00:02:40.964 Packaging",
                "00:12:24.409 Dokumentation",
            ]
        )

        # make sure audio form is valid
        audio = Audio(user=user)
        form = AudioForm({"chaptermarks": chaptermarks}, instance=audio)
        assert form.is_valid()
        cleaned_chaptermarks = form.cleaned_data["chaptermarks"]
        assert cleaned_chaptermarks[0].title == expected_first_title

        # make sure chaptermarks are not saved on commit=False
        audio = form.save(commit=False)
        assert ChapterMark.objects.count() == 0

        # make sure chaptermarks are saved in db on form.save()
        audio = form.save(commit=True)
        assert audio.chaptermarks.count() == 3
        assert audio.chaptermarks.order_by("start").first().title == expected_first_title

    def test_old_chaptermarks_are_removed(self, audio):
        ChapterMark.objects.create(audio=audio, start="00:00:28.433", title="old chaptermark")
        assert audio.chaptermarks.count() == 1

        form = AudioForm({}, instance=audio)
        assert form.is_valid()

        # assert old chaptermark was removed
        audio = form.save(commit=True)
        assert audio.chaptermarks.count() == 0

    def test_chaptermarks_from_file(self, audio, m4a_audio):
        expected_title = "News aus der Szene"
        chaptermarks_from_file = [
            {"start": "155.343000", "title": expected_title},
        ]
        audio.get_chaptermark_data_from_file = MagicMock(return_value=chaptermarks_from_file)
        form = AudioForm({}, {"m4a": m4a_audio}, instance=audio)
        assert form.is_valid()
        assert form.save()

        # make sure chaptermark was saved with correct attributes
        saved_chaptermark = audio.chaptermarks.first()
        assert saved_chaptermark.title == expected_title
        assert str(saved_chaptermark.start) == "00:02:35.343000"  # == "155.343000"

    def test_chaptermark_file_timeout_logs_and_degrades(self, audio, m4a_audio, caplog):
        audio.get_chaptermark_data_from_file = MagicMock(
            side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=30)
        )
        form = AudioForm({}, {"m4a": m4a_audio}, instance=audio)
        assert form.is_valid()

        form.save()

        assert audio.chaptermarks.count() == 0
        assert "Skipping audio chapter extraction after probe failure" in caplog.text

    def test_chaptermarks_validation_unchanged_with_collection_permissions(self, user):
        permitted_one, _permitted_two, _forbidden = _create_test_collections()
        _add_collection_permissions(user, Audio, [permitted_one])
        invalid_start = "invalid Dokumentation"
        chaptermarks = "\n".join(
            [
                "00:00:28.433 News aus der Szene",
                invalid_start,
            ]
        )

        form = AudioForm({"chaptermarks": chaptermarks}, user=user)

        assert form.is_valid() is False
        assert invalid_start in form.errors["chaptermarks"][0]


def test_get_video_form_collection_not_added_if_in_admin_form_fields(mocker):
    mocker.patch("cast.forms.Video.admin_form_fields", ("title", "original", "poster", "tags", "collection"))
    video_form = get_video_form()
    assert "collection" in video_form._meta.fields


class TestTranscriptForm:
    pytestmark = pytest.mark.django_db

    @staticmethod
    def _json_upload(name: str, payload: dict) -> SimpleUploadedFile:
        return SimpleUploadedFile(
            name=name,
            content=json.dumps(payload).encode("utf-8"),
            content_type="application/json",
        )

    def test_podlove_valid(self, audio, podlove_transcript):
        form = TranscriptForm({"audio": audio.id}, {"podlove": podlove_transcript})
        assert form.is_valid()

    def test_save_commit_false_defers_persistence_and_derivation(self, audio, mocker):
        save_with_derivations = mocker.patch("cast.forms.save_transcript_with_derivations")
        form = TranscriptForm({"audio": audio.id}, {"vtt": SimpleUploadedFile("t.vtt", b"WEBVTT\n")})
        assert form.is_valid()

        transcript = form.save(commit=False)

        assert transcript.pk is None
        save_with_derivations.assert_not_called()

    def test_podlove_invalid_json(self, audio):
        podlove = SimpleUploadedFile("podlove.json", b"not json", content_type="application/json")
        form = TranscriptForm({"audio": audio.id}, {"podlove": podlove})
        assert form.is_valid() is False
        assert "podlove" in form.errors

    def test_podlove_missing_transcripts_key(self, audio):
        podlove = self._json_upload("podlove.json", {"lines": []})
        form = TranscriptForm({"audio": audio.id}, {"podlove": podlove})
        assert form.is_valid() is False
        assert "podlove" in form.errors

    def test_podlove_transcripts_not_list(self, audio):
        podlove = self._json_upload("podlove.json", {"transcripts": "not a list"})
        form = TranscriptForm({"audio": audio.id}, {"podlove": podlove})
        assert form.is_valid() is False
        assert "podlove" in form.errors

    def test_dote_valid(self, audio):
        dote = self._json_upload(
            "dote.json",
            {
                "lines": [
                    {
                        "startTime": "00:00:00,000",
                        "endTime": "00:00:01,000",
                        "speakerDesignation": "",
                        "text": "Hello",
                    }
                ]
            },
        )
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid()

    def test_dote_missing_keys(self, audio):
        dote = self._json_upload("dote.json", {"lines": [{"startTime": "00:00:00,000"}]})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert "dote" in form.errors

    def test_dote_missing_lines_key(self, audio):
        dote = self._json_upload("dote.json", {"no_lines": []})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert "dote" in form.errors

    def test_dote_lines_not_list(self, audio):
        dote = self._json_upload("dote.json", {"lines": "not a list"})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert "dote" in form.errors

    def test_dote_valid_with_dot_and_short_fraction(self, audio):
        line = {"startTime": "00:00:00.5", "endTime": "00:00:01.250", "speakerDesignation": "", "text": "Hi"}
        dote = self._json_upload("dote.json", {"lines": [line]})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid()

    @pytest.mark.parametrize("key", ["startTime", "endTime"])
    @pytest.mark.parametrize("value", ["00:00:01;500", "1.5", "00:00:01,5000", "9" * 4301 + ":00:00,000", None])
    def test_dote_invalid_timestamp(self, audio, key, value):
        line = {"startTime": "00:00:00,000", "endTime": "00:00:01,000", "speakerDesignation": "", "text": "Hi"}
        line[key] = value
        dote = self._json_upload("dote.json", {"lines": [line]})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert "dote" in form.errors

    def test_dote_line_item_not_dict(self, audio):
        dote = self._json_upload("dote.json", {"lines": ["not a dict"]})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert "dote" in form.errors

    @pytest.mark.parametrize(
        "field_name, content, message",
        [
            ("podlove", b'\xef\xbb\xbf{"transcripts": []}', "without a byte order mark"),
            ("podlove", b'{"transcripts": [], "transcripts": []}', "not valid JSON"),
            ("dote", b'\xef\xbb\xbf{"lines": []}', "without a byte order mark"),
            ("dote", b'{"lines": [], "lines": []}', "not valid JSON"),
        ],
    )
    def test_json_upload_must_match_stored_artifact_reader(self, audio, field_name, content, message):
        upload = SimpleUploadedFile(f"{field_name}.json", content, content_type="application/json")
        form = TranscriptForm({"audio": audio.id}, {field_name: upload})
        assert form.is_valid() is False
        assert message in str(form.errors[field_name])

    def test_json_upload_over_stored_limit_gets_size_error(self, audio, monkeypatch):
        monkeypatch.setattr(parsing, "MAX_STORED_TRANSCRIPT_JSON_BYTES", 1024 * 1024)
        content = b'{"transcripts": [], "padding": "' + b"x" * (1024 * 1024) + b'"}'
        upload = SimpleUploadedFile("podlove.json", content, content_type="application/json")
        form = TranscriptForm({"audio": audio.id}, {"podlove": upload})
        assert form.is_valid() is False
        assert "exceeds the 1 MiB limit for stored transcript JSON" in str(form.errors["podlove"])

    def test_bom_json_in_vtt_field_points_to_json_field(self, audio):
        upload = SimpleUploadedFile("test.vtt", b'\xef\xbb\xbf{"transcripts": []}', content_type="text/vtt")
        form = TranscriptForm({"audio": audio.id}, {"vtt": upload})
        assert form.is_valid() is False
        assert "Upload it in the Podlove Transcript field" in str(form.errors["vtt"])

    def test_deeply_nested_json_in_vtt_field_is_a_field_error(self, audio):
        upload = SimpleUploadedFile("test.vtt", b"[" * 200_000, content_type="text/vtt")
        form = TranscriptForm({"audio": audio.id}, {"vtt": upload})
        assert form.is_valid() is False
        assert "WebVTT transcript is not valid JSON" in str(form.errors["vtt"])

    def test_vtt_valid(self, audio):
        vtt = SimpleUploadedFile(
            "test.vtt",
            b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello",
            content_type="text/vtt",
        )
        form = TranscriptForm({"audio": audio.id}, {"vtt": vtt})
        assert form.is_valid()

    def test_vtt_valid_with_bom(self, audio):
        vtt = SimpleUploadedFile(
            "test.vtt",
            b"\xef\xbb\xbfWEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello",
            content_type="text/vtt",
        )
        form = TranscriptForm({"audio": audio.id}, {"vtt": vtt})
        assert form.is_valid()

    def test_vtt_invalid_header(self, audio):
        vtt = SimpleUploadedFile("test.vtt", b"NOTVTT\n", content_type="text/vtt")
        form = TranscriptForm({"audio": audio.id}, {"vtt": vtt})
        assert form.is_valid() is False
        assert "vtt" in form.errors

    @pytest.mark.parametrize("name", ["podlove.html", "podlove.svg", "podlove.json.html", "podlove", "podlove.vtt"])
    def test_podlove_rejects_non_json_extension(self, audio, name):
        podlove = self._json_upload(name, {"transcripts": [{"text": "<script>alert(1)</script>"}]})
        form = TranscriptForm({"audio": audio.id}, {"podlove": podlove})
        assert form.is_valid() is False
        assert form.errors.as_data()["podlove"][0].code == "invalid_extension"

    @pytest.mark.parametrize("name", ["dote.html", "dote.xhtml", "dote.json.htm"])
    def test_dote_rejects_non_json_extension(self, audio, name):
        line = {"startTime": "00:00:00,000", "endTime": "00:00:01,000", "speakerDesignation": "", "text": "Hi"}
        dote = self._json_upload(name, {"lines": [line]})
        form = TranscriptForm({"audio": audio.id}, {"dote": dote})
        assert form.is_valid() is False
        assert form.errors.as_data()["dote"][0].code == "invalid_extension"

    @pytest.mark.parametrize("name", ["test.html", "test.svg", "test.vtt.html", "test.json", "test"])
    def test_vtt_rejects_non_vtt_extension(self, audio, name):
        vtt = SimpleUploadedFile(name, b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<script>x</script>")
        form = TranscriptForm({"audio": audio.id}, {"vtt": vtt})
        assert form.is_valid() is False
        assert form.errors.as_data()["vtt"][0].code == "invalid_extension"

    def test_transcript_extensions_are_case_insensitive(self, audio):
        line = {"startTime": "00:00:00,000", "endTime": "00:00:01,000", "speakerDesignation": "", "text": "Hi"}
        form = TranscriptForm(
            {"audio": audio.id},
            {
                "podlove": self._json_upload("PODLOVE.JSON", {"transcripts": []}),
                "dote": self._json_upload("Dote.Json", {"lines": [line]}),
                "vtt": SimpleUploadedFile("TEST.VTT", b"WEBVTT\n"),
            },
        )
        assert form.is_valid(), form.errors

    def test_vtt_validation_unchanged_with_collection_permissions(self, audio, user):
        permitted_one, _permitted_two, _forbidden = _create_test_collections()
        _add_collection_permissions(user, Transcript, [permitted_one])
        vtt = SimpleUploadedFile("test.vtt", b"NOTVTT\n", content_type="text/vtt")

        form = TranscriptForm({"audio": audio.id}, {"vtt": vtt}, user=user)

        assert form.is_valid() is False
        assert "vtt" in form.errors

    @pytest.mark.parametrize(
        ("field_name", "filename", "content_type", "content"),
        [
            ("podlove", "transcript.json", "application/json", b'{"transcripts":[]}'),
            ("dote", "transcript.json", "application/json", b'{"lines":[]}'),
            ("vtt", "transcript.vtt", "text/vtt", b"WEBVTT"),
        ],
    )
    def test_transcript_upload_cap_accepts_exact_size_and_rejects_larger(
        self, audio, settings, field_name, filename, content_type, content
    ):
        settings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES = len(content)
        exact = SimpleUploadedFile(filename, content, content_type=content_type)
        assert TranscriptForm({"audio": audio.id}, {field_name: exact}).is_valid()

        over_cap = SimpleUploadedFile(filename, content + b" ", content_type=content_type)
        form = TranscriptForm({"audio": audio.id}, {field_name: over_cap})

        assert form.is_valid() is False
        assert form.errors.as_data()[field_name][0].code == "file_too_large"
        assert form.errors[field_name] == [
            f"Transcript file is too large. The maximum allowed size is {filesizeformat(len(content))}."
        ]

    def test_load_json_handles_seek_failure_in_finally(self):
        class FlakySeek(io.BytesIO):
            def __init__(self, value: bytes):
                super().__init__(value)
                self._seek_calls = 0

            def seek(self, *args, **kwargs):
                self._seek_calls += 1
                if self._seek_calls == 4:
                    raise OSError("seek failed")
                return super().seek(*args, **kwargs)

        payload = {"transcripts": []}
        file_obj = FlakySeek(json.dumps(payload).encode())
        assert TranscriptForm._load_json(file_obj, field_label="Podlove", max_bytes=1024) == payload

    def test_load_json_accepts_text_stream(self):
        payload = {"transcripts": []}
        assert (
            TranscriptForm._load_json(io.StringIO(json.dumps(payload)), field_label="Podlove", max_bytes=1024)
            == payload
        )

    def test_read_header_handles_str_and_seek_failure(self):
        class FlakySeek(io.StringIO):
            def __init__(self, value: str):
                super().__init__(value)
                self._seek_calls = 0

            def seek(self, *args, **kwargs):
                self._seek_calls += 1
                if self._seek_calls > 1:
                    raise OSError("seek failed")
                return super().seek(*args, **kwargs)

        file_obj = FlakySeek("WEBVTT\n")
        header = TranscriptForm._read_header(file_obj)
        assert header.startswith("WEBVTT")


@pytest.mark.django_db
@pytest.mark.parametrize("title", ["Intro", "Changed"])
@pytest.mark.parametrize("source", ["text", "ffprobe"])
def test_title_only_chapter_sources_preserve_urls(audio, m4a_audio, mocker, title, source):
    old = ChapterMark.objects.create(
        audio=audio,
        start="00:00:00",
        title="Intro",
        link="https://example.test/link",
        image="https://example.test/image",
    )
    data = {"chaptermarks": f"00:00:00 {title}"} if source == "text" else {}
    files = {} if source == "text" else {"m4a": m4a_audio}
    mocker.patch.object(audio, "get_chaptermark_data_from_file", return_value=[{"start": "0", "title": title}])
    form = AudioForm(data, files=files, instance=audio)
    form.is_valid()
    if source == "ffprobe":
        audio.m4a = "cast_audio/previous.m4a"
    form.save_chaptermarks(audio)
    old.refresh_from_db()
    assert old.title == title
    assert old.link == "https://example.test/link"
    assert old.image == "https://example.test/image"
    assert audio.chaptermarks.count() == 1


@pytest.mark.django_db
def test_duplicate_chapter_starts_are_form_errors():
    form = AudioForm({"chaptermarks": "00:00:00 Intro\n0:0 Other"})
    form.is_valid()
    assert form.errors["chaptermarks"] == ["Duplicate chapter start"]


@pytest.mark.django_db
def test_chapter_text_admin_round_trip_twice(audio):
    from cast.views.audio import _audio_edit_form_initial

    old = ChapterMark.objects.create(
        audio=audio,
        start="00:00:00",
        title="Intro",
        link="https://example.test/link",
        image="https://example.test/image",
    )
    for _ in range(2):
        form = AudioForm(_audio_edit_form_initial(audio), instance=audio)
        assert form.is_valid(), form.errors
        form.save()
        old.refresh_from_db()
        assert old.title == "Intro"
        assert old.link == "https://example.test/link"
        assert old.image == "https://example.test/image"
        assert audio.chaptermarks.count() == 1
