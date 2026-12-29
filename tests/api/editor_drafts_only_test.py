"""A token with ``drafts_only`` changes nothing that visitors see now or will see on schedule."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from cast.api.editor import transcripts as editor_transcripts
from cast.api.editor.media import audio_files_revision
from cast.models import Audio, Transcript
from tests.factories import EpisodeFactory, PostFactory

pytestmark = pytest.mark.django_db

CODES = {"published": "published_post", "scheduled": "scheduled_post", "draft": None}
WEBVTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Ada>Hello.\n"


@pytest.fixture
def client(api_client, admin_user):
    token = SimpleNamespace(scope="write", drafts_only=True)
    api_client.force_authenticate(user=admin_user, token=token)
    return api_client


def bring_to(page, state):
    """Save a revision of the page and publish, schedule or leave it."""
    if state == "scheduled":
        page.go_live_at = timezone.now() + timedelta(days=1)
    revision = page.save_revision()
    if state != "draft":
        revision.publish()
    page.refresh_from_db()
    assert page.live is (state == "published")
    return page


def audio_block(audio):
    return json.dumps([{"type": "overview", "value": [{"type": "audio", "value": audio.pk}]}])


def source(audio):
    return {"audio": audio.pk, "base_files_revision": audio_files_revision(audio)}


def refusals(client, audio, episode):
    """Status and code of every request that changes the audio or its transcript."""
    detail_url = reverse("cast:api:editor_media_audio_detail", kwargs={"pk": audio.pk})
    transcript_url = reverse("cast:api:editor_episode_transcript", kwargs={"pk": episode.pk})
    upload = SimpleUploadedFile("a.vtt", WEBVTT)
    responses = [
        client.patch(detail_url, {"chaptermarks": "00:00:01 Changed"}),
        client.put(transcript_url, {"transcript": upload, "base_revision": "", **source(audio)}, format="multipart"),
        client.post(transcript_url),
    ]
    return [(response.status_code, response.json().get("code")) for response in responses]


@pytest.mark.parametrize("state", CODES)
@pytest.mark.parametrize("kind", ["post", "episode"])
def test_pages(client, blog, podcast, audio, kind, state):
    if kind == "post":
        page = PostFactory(parent=blog, title="Page", slug="page", live=False)
    else:
        page = EpisodeFactory(parent=podcast, title="Page", slug="page", live=False, podcast_audio=audio)
    page = bring_to(page, state)
    revisions = page.revisions.count()

    # Without ``require_unpublished``: the server decides.
    response = client.patch(
        reverse(f"cast:api:editor_{kind}_detail", kwargs={"pk": page.pk}),
        {"base_revision_id": page.latest_revision_id, "title": "Changed"},
        format="json",
    )

    if code := CODES[state]:
        assert (response.status_code, response.json()["code"]) == (409, code)
        assert page.revisions.count() == revisions
    else:
        assert response.status_code == 200, response.content


@pytest.mark.parametrize("state", CODES)
@pytest.mark.parametrize("use", ["podcast_audio", "text of a post"])
def test_audio_chapters_and_transcript(client, blog, podcast, audio, mocker, use, state):
    enqueue = mocker.patch.object(
        editor_transcripts,
        "enqueue_audio_transcript_generation",
        return_value=SimpleNamespace(enqueued=True, generation=None),
    )
    if use == "podcast_audio":
        page = EpisodeFactory(parent=podcast, title="Page", slug="page", live=False, podcast_audio=audio)
    else:
        page = PostFactory(parent=blog, title="Page", slug="page", live=False, body=audio_block(audio))
    bring_to(page, state)
    # The token reaches the audio through a draft of its own, too.
    draft = EpisodeFactory(parent=podcast, title="Draft", slug="draft", live=False, podcast_audio=audio)
    draft.save_revision()

    answers = refusals(client, audio, draft)

    if code := CODES[state]:
        assert answers == [(409, code)] * 3
        assert not audio.chaptermarks.exists()
        assert not Transcript.objects.filter(audio=audio).exists()
        enqueue.assert_not_called()
    else:
        assert answers == [(200, None), (201, None), (202, None)]


def test_an_audio_only_in_the_draft_of_a_live_episode_is_free(client, user, episode):
    new = Audio.objects.create(user=user, title="New")
    episode.podcast_audio = new
    episode.save_revision()
    assert (
        client.patch(reverse("cast:api:editor_media_audio_detail", kwargs={"pk": new.pk}), {"title": "Renamed"})
        .json()["title"]
        .startswith("Renamed")
    )


def test_publishing_changes_of_a_live_page_is_refused_even_with_the_scope(api_client, admin_user, episode):
    episode.title = "Changed"
    episode.save_revision()
    url = reverse("cast:api:editor_episode_publish", kwargs={"pk": episode.pk})
    token = SimpleNamespace(scope="write publish", drafts_only=True)
    api_client.force_authenticate(user=admin_user, token=token)
    assert api_client.post(url).json()["code"] == "published_post"
    episode.refresh_from_db()
    assert episode.title != "Changed"


@pytest.mark.parametrize("token", [None, SimpleNamespace(scope="write"), SimpleNamespace(drafts_only=False)])
def test_all_others_change_published_things_as_before(api_client, admin_user, episode, token):
    episode.save_revision().publish()
    episode.refresh_from_db()
    api_client.force_authenticate(user=admin_user, token=token)
    audio_url = reverse("cast:api:editor_media_audio_detail", kwargs={"pk": episode.podcast_audio_id})
    assert api_client.patch(audio_url, {"chaptermarks": "00:00:01 Changed"}).status_code == 200
    upload = SimpleUploadedFile("a.vtt", WEBVTT)
    transcript_url = reverse("cast:api:editor_episode_transcript", kwargs={"pk": episode.pk})
    data = {"transcript": upload, **source(episode.podcast_audio)}
    assert api_client.put(transcript_url, data, format="multipart").status_code == 201
    response = api_client.patch(
        reverse("cast:api:editor_episode_detail", kwargs={"pk": episode.pk}),
        {"base_revision_id": episode.latest_revision_id, "title": "Changed"},
        format="json",
    )
    assert response.status_code == 200, response.content
