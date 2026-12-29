"""The whole way of a finished episode: from the files of a production to the page, only through the API."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from cast.models import Audio, Episode, Transcript

OGG = b"OggS\x00\x02\x00\x00\x00\x00" + b"\x00" * 64
FILES = {
    "mp3": ("episode.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 64, "audio/mpeg"),
    "m4a": ("episode.m4a", b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 64, "audio/mp4"),
    "oga": ("episode.ogg", OGG, "audio/ogg"),
    "opus": ("episode.opus", OGG, "audio/ogg"),
}
CHAPTERS = "00:00:00 Intro\n00:12:34.567 Main topic"
WEBVTT = """WEBVTT

NOTE Transcription by a synthetic service

1
00:00:00.690 --> 00:00:03.140
<v Ada Example>Hello and welcome.

2
00:00:03.500 --> 00:00:05.000
<v Grace &amp; Co>Good to be here,
thanks.
"""


@pytest.mark.django_db
def test_finished_episode_from_upload_to_page(api_client, client, admin_user, podcast, mocker, settings, tmp_path):
    settings.CAST_MEDIA_UPLOAD_LOCK_DIR = str(tmp_path)  # admits the next file as soon as one is stored
    mocker.patch(
        "cast.models.audio.run_media_probe", return_value=subprocess.CompletedProcess([], 0, stdout=b"900.000000\n")
    )
    api_client.force_authenticate(user=admin_user, token=SimpleNamespace(scope="write", drafts_only=True))

    def call(method, url, status, data=None, format="json"):
        response = getattr(api_client, method)(url, data, format=format)
        assert response.status_code == status, response.content
        return response.json()

    def file(field):
        return {field: SimpleUploadedFile(FILES[field][0], FILES[field][1], content_type=FILES[field][2])}

    # Each file in a request of its own; the chapters come with the first one.
    audios_url = reverse("cast:api:editor_media_audios")
    fields = {"title": "Finished", "subtitle": "Sub", "chaptermarks": CHAPTERS}
    fields["transcript_diarization_mode"] = "enabled"
    audio = call("post", audios_url, 201, {**fields, **file("mp3")}, "multipart")
    audio_url = reverse("cast:api:editor_media_audio_detail", kwargs={"pk": audio["id"]})
    for field in ("m4a", "oga", "opus"):
        condition = {"base_metadata_revision": audio["metadata_revision"]}
        audio = call("patch", audio_url, 200, {**condition, **file(field)}, "multipart")
    assert all(audio[field] for field in FILES)
    assert audio["chaptermarks"] == "00:00:00 Intro\n00:12:34.567000 Main topic"

    episode_fields = {
        "title": "Finished",
        "slug": "finished",
        "seo_title": "Finished episode",
        "search_description": "What it is about",
        "tags": ["python", "news"],
        "keywords": "python,news",
        "explicit": 2,
        "podcast_audio": {"id": audio["id"]},
        "overview": [
            {"type": "paragraph", "value": "<p>The <b>description</b>.</p>"},
            {"type": "audio", "value": {"id": audio["id"]}},
        ],
        "detail": [
            {"type": "paragraph", "value": '<h2>Shownotes</h2><ul><li><a href="https://example.com/">A</a></li></ul>'}
        ],
    }
    create = {"parent": {"id": podcast.pk}, **episode_fields}
    episodes_url = reverse("cast:api:editor_episode_create")
    episode = call("post", episodes_url, 201, create)
    # The same slug under the same podcast never makes a second episode.
    assert "slug" in call("post", episodes_url, 400, create)["errors"]
    assert Episode.objects.child_of(podcast).count() == 1

    people = [{"slug": "ada", "role": "host"}, {"slug": "grace", "role": "guest"}]
    for slug, name in (("ada", "Ada Example"), ("grace", "Grace & Co")):
        call("post", reverse("cast:api:editor_contributors"), 201, {"slug": slug, "display_name": name})
    episode_url = reverse("cast:api:editor_episode_detail", kwargs={"pk": episode["id"]})
    condition = {"base_revision_id": episode["latest_revision_id"], "require_unpublished": True}
    episode = call("patch", episode_url, 200, {"contributors": people, **condition})

    transcript_url = reverse("cast:api:editor_episode_transcript", kwargs={"pk": episode["id"]})
    assert "PUT" in api_client.options(transcript_url)["Allow"]
    assert call("get", transcript_url, 200)["transcript"] is None

    def send(status):
        upload = SimpleUploadedFile("episode.vtt", WEBVTT.encode(), content_type="text/vtt")
        source = {"audio": audio["id"], "base_files_revision": audio["files_revision"]}
        return call("put", transcript_url, status, {"transcript": upload, "base_revision": "", **source}, "multipart")

    sent = send(201)
    assert sent["changed"] is True
    assert sent["transcript"]["preview_speaker_labels"] == ["Ada Example", "Grace & Co"]
    assert [row["contributor"]["slug"] for row in sent["transcript"]["speaker_mappings"]] == ["ada", "grace"]
    assert send(200)["transcript"] == sent["transcript"]

    # A second run finds everything as it left it.
    assert call("get", audio_url, 200) == audio
    assert call("get", episode_url, 200) == episode
    assert episode["status"] == "draft"
    assert "The <b>description</b>." in episode["overview"][0]["value"]

    names = ["Ada Example", "Grace & Co"]
    transcript = Transcript.objects.get(audio=audio["id"])
    assert [segment["speaker"] for segment in transcript.podlove_data["transcripts"]] == names
    assert [line["speakerDesignation"] for line in transcript.dote_data["lines"]] == names
    stored_cues = transcript._load_text_file("vtt")
    assert "<v Ada Example>Hello and welcome.\n" in stored_cues
    assert "<v Grace & Co>Good to be here, thanks.\n" in stored_cues

    # Somebody publishes it in the CMS. From then on the token cannot touch it.
    page = Episode.objects.get(pk=episode["id"])
    page.get_latest_revision().publish()
    page.refresh_from_db()
    assert call("patch", audio_url, 409, {"title": "Late"})["code"] == "published_post"
    assert send(409)["code"] == "published_post"

    html = client.get(page.url).content.decode()
    assert "The <b>description</b>." in html
    assert "https://example.com/" in html
    anchor = {"episode_id": page.pk}
    podlove = client.get(reverse("cast:podlove-transcript-json", args=[transcript.pk]), anchor).json()
    assert [segment["speaker"] for segment in podlove["transcripts"]] == names
    index = client.get(reverse("cast:podcastindex-transcript-json", args=[transcript.pk]), anchor).json()
    assert [segment["speaker"] for segment in index["segments"]] == names
    cues = client.get(reverse("cast:webvtt-transcript", args=[transcript.pk]), anchor).content.decode()
    assert "<v Ada Example>Hello and welcome." in cues and "<v Grace & Co>Good to be here, thanks." in cues
    text = client.get(reverse("cast:episode-transcript", args=[podcast.slug, page.slug])).content.decode()
    assert "Ada Example" in text and "Grace &amp; Co" in text and "Good to be here, thanks." in text
    marks = client.get(reverse("cast:api:audio_podlove_detail", args=[audio["id"], page.pk])).json()["chapters"]
    assert [mark["title"] for mark in marks] == ["Intro", "Main topic"]
    assert json.dumps(marks).count("00:12:34.567") == 1
    assert Audio.objects.get(pk=audio["id"]).title == "Finished"
