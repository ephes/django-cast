"""Uploading audio with one file field that recognizes the format (CAST_AUDIO_UPLOAD_SINGLE_FILE)."""

from datetime import timedelta
from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import translation

from cast.models import Audio

pytestmark = pytest.mark.django_db

PREFIX = "media-chooser-upload"
MP3 = b"ID3" + b"\x00" * 32
OGG = b"OggS" + b"\x00" * 32


@pytest.fixture
def one_field(settings, tmp_path, mocker):
    settings.CAST_AUDIO_UPLOAD_SINGLE_FILE = True
    settings.MEDIA_ROOT = tmp_path
    mocker.patch("cast.models.audio.Audio._get_audio_duration", return_value=timedelta(seconds=1))


def upload(name, content):
    return SimpleUploadedFile(name, content, content_type="application/octet-stream")


def choose(admin_client, file=None, **data):
    data = {f"{PREFIX}-{name}": value for name, value in {"title": "New", **data}.items()}
    if file is not None:
        data[f"{PREFIX}-file"] = file
    return admin_client.post(reverse("castaudio:chooser_upload"), data)


@pytest.mark.parametrize(
    ("name", "content", "audio_format"),
    [
        ("Episode.MP3", MP3, "mp3"),
        ("episode.oga", OGG, "oga"),
        ("episode.ogg", OGG, "oga"),
        ("episode.opus", OGG, "opus"),
    ],
)
def test_the_format_follows_from_the_file(admin_client, one_field, name, content, audio_format):
    response = choose(admin_client, upload(name, content))
    assert response.json()["step"] == "audio_chosen"
    audio = Audio.objects.get()
    assert audio.file_formats == audio_format
    assert getattr(audio, audio_format).read() == content


def test_a_real_file_keeps_its_chapters_and_details(admin_client, one_field, m4a_audio):
    response = choose(admin_client, m4a_audio, subtitle="Sub", tags="one, two", chaptermarks="00:00:01 Start")
    assert response.json()["step"] == "audio_chosen"
    audio = Audio.objects.get()
    assert (audio.file_formats, audio.subtitle, audio.chaptermarks.get().title) == ("m4a", "Sub", "Start")
    assert set(audio.tags.names()) == {"one", "two"}


@pytest.mark.parametrize(
    ("file", "message"),
    [
        (None, "Dieses Feld ist zwingend erforderlich."),
        (upload("cover.png", b"\x89PNG"), "Diese Datei lässt sich nicht als Podcast-Audio verwenden."),
        (upload("no extension", MP3), "Diese Datei lässt sich nicht als Podcast-Audio verwenden."),
        (upload("text.mp3", b"no audio"), "MP3-Audio:"),
    ],
)
def test_a_refused_file_has_its_message_at_the_field(admin_client, one_field, settings, file, message):
    settings.LANGUAGE_CODE = "de"
    with translation.override("de"):
        response = choose(admin_client, file)
    form = response.context["uploadform"]
    assert list(form.errors) == ["file"]
    assert message in form.errors["file"][0]
    assert form.errors["file"][0] in unescape(response.json()["html"])
    assert not Audio.objects.exists()


def test_details_are_folded_away_unless_they_have_an_error(admin_client, one_field):
    html = admin_client.get(reverse("castaudio:chooser")).json()["html"]
    before, details = html.split("<details>")
    assert [name for name in ("title", "file") if f'name="{PREFIX}-{name}"' in before] == ["title", "file"]
    for name in ("subtitle", "transcript_diarization_mode", "tags", "chaptermarks"):
        assert details.count(f'name="{PREFIX}-{name}"') == 1
        assert f'name="{PREFIX}-{name}"' not in before
    for audio_format in Audio.audio_formats:
        assert f'name="{PREFIX}-{audio_format}"' not in html

    response = choose(admin_client, upload("a.mp3", MP3), chaptermarks="no time")
    assert "<details open>" in response.json()["html"]


def test_the_page_to_add_audio_has_the_same_form(admin_client, one_field):
    url = reverse("castaudio:add")
    content = admin_client.get(url).content.decode()
    assert content.count('type="file"') == 1
    assert "<details>" in content
    admin_client.post(url, {"title": "Added", "file": upload("a.mp3", MP3)})
    audio = Audio.objects.get()
    assert audio.file_formats == "mp3"
    # Other formats can be added to an existing audio.
    content = admin_client.get(reverse("castaudio:edit", args=(audio.pk,))).content.decode()
    assert content.count('type="file"') == 4


def test_sites_keep_one_field_per_format_by_default(admin_client):
    html = admin_client.get(reverse("castaudio:chooser")).json()["html"]
    assert html.count('type="file"') == 4
    assert "<details" not in html


def test_a_refused_upload_leaves_no_message_for_the_next_page(admin_client):
    file = SimpleUploadedFile("memo.m4a", b"\x00\x00\x00\x18ftypM4A ", content_type="audio/mp4")
    response = choose(admin_client, **{"mp3": file})
    assert "mp3" in response.context["uploadform"].errors
    assert list(get_messages(response.wsgi_request)) == []
    assert "could not be saved" not in admin_client.get(reverse("wagtailadmin_home")).content.decode()
