"""Public transcript output opens only the file it shows, and its visibility is decided on every request."""

import pytest
from django.urls import reverse
from wagtail.models import PageViewRestriction

from cast.devdata import create_transcript
from cast.models import Contributor, EpisodeContributor, TranscriptSpeakerMapping

pytestmark = pytest.mark.django_db

VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<v Speaker 1>Mapped line</v>\n"


@pytest.fixture
def transcript(episode):
    """A transcript in all three formats whose only voice is approved as the contributor Alice."""
    alice = Contributor.objects.create(display_name="Alice", slug="alice")
    EpisodeContributor.objects.create(episode=episode, contributor=alice, role=EpisodeContributor.ROLE_HOST)
    transcript = create_transcript(
        audio=episode.podcast_audio,
        podlove={"transcripts": [{"start": "00:00:00.000", "speaker": "Speaker 1", "text": "Mapped line"}]},
        dote={
            "lines": [
                {
                    "startTime": "00:00:00,000",
                    "endTime": "00:00:01,000",
                    "speakerDesignation": "Speaker 1",
                    "text": "Mapped line",
                }
            ]
        },
        vtt=VTT,
    )
    approve(transcript, contributor=alice)
    return transcript


def approve(transcript, **target):
    TranscriptSpeakerMapping.objects.filter(transcript=transcript, speaker_label="Speaker 1").update(
        **{"contributor": None, "display_name": "", **target},
        review_state=TranscriptSpeakerMapping.ReviewState.APPROVED,
        source_artifact_fingerprint=transcript.mapping_fingerprint(),
    )


@pytest.fixture
def opened(transcript, mocker):
    """Names of the transcript files opened from now on."""
    storage = transcript.podlove.storage
    names: list[str] = []
    original = storage.open

    def open_and_record(name, mode="rb"):
        names.append(name)
        return original(name, mode)

    mocker.patch.object(storage, "open", side_effect=open_and_record)
    return names


@pytest.fixture
def page_url(episode):
    return reverse("cast:episode-transcript", kwargs={"blog_slug": episode.blog.slug, "episode_slug": episode.slug})


def test_transcript_page_opens_only_the_podlove_file_once(client, transcript, opened, page_url):
    content = client.get(page_url).content.decode()

    assert "Alice" in content
    assert "Speaker 1" not in content
    assert opened == [transcript.podlove.name]


@pytest.mark.parametrize(
    "url_name,field_name",
    [
        ("cast:podlove-transcript-json", "podlove"),
        ("cast:podcastindex-transcript-json", "dote"),
        ("cast:webvtt-transcript", "vtt"),
    ],
)
def test_transcript_file_endpoints_open_only_their_own_file_once(client, transcript, opened, url_name, field_name):
    content = client.get(reverse(url_name, kwargs={"pk": transcript.pk})).content.decode()

    assert "Alice" in content
    assert "Speaker 1" not in content
    assert opened == [getattr(transcript, field_name).name]


def test_one_off_name_is_public_unless_any_file_uses_it_as_raw_label(client, episode, transcript, page_url):
    # Given an approved one-off name that no file uses as a raw label
    approve(transcript, display_name="Studio Guest")
    assert "Studio Guest" in client.get(page_url).content.decode()

    # When only the WebVTT file has that name as a raw label
    transcript.delete()
    collision = create_transcript(
        audio=episode.podcast_audio,
        podlove={"transcripts": [{"start": "00:00:00.000", "speaker": "Speaker 1", "text": "Mapped line"}]},
        vtt=VTT.replace("Speaker 1", "Studio Guest"),
    )
    approve(collision, display_name="Studio Guest")

    # Then the page does not show it, although it renders the Podlove file
    content = client.get(page_url).content.decode()
    assert "Mapped line" in content
    assert "Studio Guest" not in content


def test_hiding_a_contributor_changes_the_next_request(client, transcript, page_url):
    assert "Alice" in client.get(page_url).content.decode()

    Contributor.objects.update(visible=False)

    content = client.get(page_url).content.decode()
    assert "Mapped line" in content
    assert "Alice" not in content
    assert "Speaker 1" not in content


@pytest.mark.parametrize("change", ["unpublish", "restrict"])
def test_withdrawn_episode_denies_the_next_request_without_opening_a_file(
    client, episode, transcript, opened, page_url, change
):
    urls = [page_url, reverse("cast:podlove-transcript-json", kwargs={"pk": transcript.pk})]
    assert [client.get(url).status_code for url in urls] == [200, 200]
    opened.clear()

    if change == "unpublish":
        episode.unpublish()
    else:
        PageViewRestriction.objects.create(page=episode, restriction_type=PageViewRestriction.LOGIN)

    assert [client.get(url).status_code for url in urls] == [404, 404]
    assert opened == []
