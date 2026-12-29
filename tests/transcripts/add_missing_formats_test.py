"""Transcripts that only have the file for the player get the files for podcast apps."""

import copy
from io import StringIO
from xml.etree import ElementTree

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.urls import reverse

from cast.devdata import create_audio
from cast.models import Transcript, TranscriptSpeakerMapping
from cast.transcripts import services
from tests.transcripts.known_speaker_apply_helpers import DOTE, PODLOVE, VTT, make_transcript

pytestmark = pytest.mark.django_db

NAMED = copy.deepcopy(PODLOVE)
NAMED["transcripts"][0].update(speaker="SPEAKER_00", voice="SPEAKER_00")


def run(*args):
    out = StringIO()
    call_command("add_missing_transcript_formats", *args, stdout=out, stderr=out)
    return out.getvalue()


def names(transcript):
    transcript = Transcript.objects.get(pk=transcript.pk)
    return {name: getattr(transcript, name).name or "" for name in ("podlove", "vtt", "dote")}


def approve(transcript, name):
    transcript.sync_speaker_mappings()
    [mapping] = transcript.speaker_mappings.all()
    services.record_speaker_mapping_decisions([services.SpeakerMappingDecision(mapping, None, name)])


def test_feed_links_the_new_files_and_they_answer(client, episode, use_dummy_cache_backend):
    transcript = make_transcript(episode.podcast_audio, podlove=NAMED)
    approve(transcript, "Anna")
    before = names(transcript)

    def feed_links():
        feed = reverse("cast:podcast_feed_rss", kwargs={"slug": episode.podcast.slug, "audio_format": "m4a"})
        root = ElementTree.fromstring(client.get(feed).content)
        return [link.get("url") for link in root.iterfind(".//{https://podcastindex.org/namespace/1.0/}transcript")]

    assert feed_links() == []
    assert run() == f"transcript {transcript.pk}: vtt, dote\ntranscripts=1 completed=1 failed=0\n"

    vtt, index = [client.get(url) for url in feed_links()]
    assert vtt.content.decode() == (
        "WEBVTT\n\n00:00:10.000 --> 00:00:12.500\n<v Anna>a\n\n"
        "00:00:12.500 --> 00:00:15.000\nb\n\n00:00:15.000 --> 00:00:17.000\nc\n"
    )
    assert index.json()["segments"][0] == {"startTime": 10.0, "endTime": 12.5, "speaker": "Anna", "body": "a"}
    after = names(transcript)
    assert after["podlove"] == before["podlove"]
    assert run() == "transcripts=1 completed=0 failed=0\n"
    assert names(transcript) == after


@pytest.mark.parametrize("fingerprint", [True, False])
def test_approved_speakers_stay_approved(episode, fingerprint):
    transcript = make_transcript(episode.podcast_audio, podlove=NAMED)
    if not fingerprint:  # stored before there was one
        Transcript.objects.update(source_fingerprint="")
        transcript.refresh_from_db()
    approve(transcript, "Anna")

    run()

    transcript = Transcript.objects.get(pk=transcript.pk)
    [mapping] = transcript.speaker_mappings.all()
    assert mapping.review_state == TranscriptSpeakerMapping.ReviewState.APPROVED
    assert mapping.is_current_for_fingerprint(transcript.mapping_fingerprint())


@pytest.mark.parametrize(
    ("files", "added"),
    [
        ({"podlove": PODLOVE, "vtt": VTT}, ["dote"]),
        ({"podlove": PODLOVE, "dote": DOTE}, ["vtt"]),
        ({"podlove": PODLOVE, "vtt": VTT, "dote": DOTE}, []),
        ({"vtt": VTT}, []),
    ],
)
def test_existing_files_stay(episode, files, added):
    transcript = make_transcript(episode.podcast_audio, **files)
    before = names(transcript)

    run()

    after = names(transcript)
    assert [name for name in ("vtt", "dote") if after[name] != before[name]] == added
    assert all(after[name] == before[name] for name in files)
    assert all(after[name] for name in added)


def test_dry_run_writes_nothing(episode):
    transcript = make_transcript(episode.podcast_audio, podlove=PODLOVE)
    before = names(transcript)

    assert f"transcript {transcript.pk}: vtt, dote\n" in (output := run("--dry-run"))

    assert output.endswith("dry run, nothing written\n")
    assert names(transcript) == before


def test_a_failure_does_not_stop_the_others(episode, monkeypatch):
    empty = make_transcript(episode.podcast_audio, podlove={"transcripts": []})
    broken = make_transcript(create_audio(), podlove=PODLOVE)
    healthy = make_transcript(create_audio(), podlove=PODLOVE)
    broken_name = broken.podlove.name
    open_file = FileSystemStorage.open

    def fail(self, name, mode="rb"):
        if name == broken_name:
            raise RuntimeError("private detail")
        return open_file(self, name, mode)

    monkeypatch.setattr(FileSystemStorage, "open", fail)
    out = StringIO()
    with pytest.raises(CommandError, match="2 transcript"):
        call_command("add_missing_transcript_formats", stdout=out, stderr=out)

    assert f"transcript {empty.pk}: failed (The transcript has no text with times.)\n" in out.getvalue()
    assert f"transcript {broken.pk}: failed (RuntimeError)\n" in out.getvalue()
    assert "transcripts=3 completed=1 failed=2\n" in out.getvalue()
    assert names(healthy)["vtt"] and not names(empty)["vtt"]


def test_a_change_in_the_meantime_wins(episode):
    transcript = make_transcript(episode.podcast_audio, podlove=PODLOVE)
    stale = Transcript.objects.get(pk=transcript.pk)
    transcript.vtt.save("own.vtt", ContentFile(VTT.encode()))
    stored = names(transcript)

    with pytest.raises(services.TranscriptEditConflict):
        services.add_missing_feed_formats(stale)

    assert names(transcript) == stored
