"""A renamed contributor keeps their passages in published transcripts, under the new name."""

import copy
from io import StringIO

import pytest
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command

from cast.devdata import create_audio
from cast.models import Contributor, Episode, EpisodeContributor, Transcript
from cast.transcripts import passages, services
from cast.transcripts.public import public_dote_data, public_podlove_data, public_webvtt_content
from tests.transcripts.known_speaker_apply_helpers import DOTE, PODLOVE, SPEAKERS, VTT, make_transcript

pytestmark = pytest.mark.django_db

APPROVED = "approved"
UNMAPPED = "unmapped"


def credit(episode, name, slug=None, **kwargs):
    contributor = Contributor.objects.create(display_name=name, slug=slug or name.lower().replace(" ", "-"), **kwargs)
    EpisodeContributor.objects.create(episode=episode, contributor=contributor)
    return contributor


def rename(contributor, name):
    contributor.display_name = name
    contributor.save()


def public_speakers(transcript, episode):
    """The names readers see, per passage; every stored format has to agree."""
    transcript = Transcript.objects.get(pk=transcript.pk)
    episode = Episode.objects.get(pk=episode.pk)
    podlove = public_podlove_data(transcript.podlove_data, transcript, episode=episode)["transcripts"]
    names = [row.get("speaker") or "" for row in podlove]
    dote = public_dote_data(transcript.dote_data, transcript, episode=episode)["lines"]
    assert [row.get("speakerDesignation") or "" for row in dote] == names
    webvtt = public_webvtt_content(transcript._load_text_file("vtt"), transcript, episode=episode)
    for name in filter(None, names):
        assert f"<v {name}>" in webvtt
    assert webvtt.count("<v ") == len([name for name in names if name])
    return names


def rows(transcript):
    return {row.speaker_label: (row.review_state, row.contributor_id) for row in transcript.speaker_mappings.all()}


@pytest.fixture
def transcript(episode):
    return make_transcript(
        episode.podcast_audio,
        podlove=copy.deepcopy(PODLOVE),
        dote=copy.deepcopy(DOTE),
        vtt=VTT,
        speakers=copy.deepcopy(SPEAKERS),
    )


@pytest.fixture
def stored_before(transcript):
    """A transcript with applied names whose rows were never assigned, as earlier releases left them."""
    transcript.apply_known_speaker_suggestions(smooth=False)
    transcript.speaker_mappings.all().delete()
    return transcript


def assign_stored(*args):
    out = StringIO()
    call_command("assign_transcript_speakers", *args, stdout=out, stderr=out)
    return out.getvalue()


def test_applied_names_follow_a_rename(episode, transcript):
    johannes, dominik = credit(episode, "Johannes"), credit(episode, "Dominik")
    transcript.apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes", "", "Dominik"]
    assert rows(transcript) == {"Johannes": (APPROVED, johannes.pk), "Dominik": (APPROVED, dominik.pk)}

    rename(johannes, "Johannes Beispiel")

    assert public_speakers(transcript, episode) == ["Johannes Beispiel", "", "Dominik"]
    # Applying the old suggestions again keeps the person.
    Transcript.objects.get(pk=transcript.pk).apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes Beispiel", "", "Dominik"]


def test_name_chosen_for_a_passage_follows_a_rename(episode, transcript):
    alice = credit(episode, "Alice")
    passages.change_speaker(transcript, 12500, "Alice")
    rename(alice, "Alice Beispiel")
    assert public_speakers(transcript, episode) == ["", "Alice Beispiel", ""]


def test_withdrawn_and_rejected_names_stay_hidden_after_a_rename(episode, transcript):
    johannes = credit(episode, "Johannes")
    credit(episode, "Dominik")
    transcript.save_known_speaker_editor_decisions(
        {1: {"action": "correct", "speaker": "Johannes"}, 2: {"action": "correct", "speaker": "Johannes"}}
    )
    transcript.apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes", "Johannes", "Johannes"]

    transcript = Transcript.objects.get(pk=transcript.pk)
    transcript.save_known_speaker_editor_decisions({1: None, 2: {"action": "reject", "speaker": ""}})
    transcript.apply_known_speaker_suggestions(smooth=False)
    rename(johannes, "Johannes Beispiel")

    assert public_speakers(transcript, episode) == ["Johannes Beispiel", "", ""]


def test_withdrawing_the_only_name_keeps_it_hidden_after_a_rename(episode, transcript):
    alice = credit(episode, "Alice")
    transcript.save_known_speaker_editor_decisions({1: {"action": "correct", "speaker": "Alice"}})
    transcript.apply_known_speaker_suggestions(smooth=False)
    transcript = Transcript.objects.get(pk=transcript.pk)
    transcript.save_known_speaker_editor_decisions({1: None})
    transcript.apply_known_speaker_suggestions(smooth=False)
    rename(alice, "Alice Beispiel")
    assert public_speakers(transcript, episode) == ["", "", ""]


@pytest.mark.parametrize("hide", ["contributor", "credit"])
def test_names_that_are_not_public_stay_hidden_after_a_rename(episode, transcript, hide):
    johannes = credit(episode, "Johannes")
    transcript.apply_known_speaker_suggestions(smooth=False)
    if hide == "contributor":
        johannes.visible = False
    else:
        episode.contributor_assignments.all().delete()
        EpisodeContributor.objects.filter(contributor=johannes).delete()
    rename(johannes, "Johannes Beispiel")
    assert public_speakers(transcript, episode) == ["", "", ""]


def test_only_an_unambiguous_visible_contributor_is_assigned(episode, transcript):
    credit(episode, "Johannes", "johannes-1")
    credit(episode, "Johannes", "johannes-2", visible=False)
    credit(episode, "Dominik", visible=False)
    transcript.apply_known_speaker_suggestions(smooth=False)
    assert rows(transcript) == {"Johannes": (UNMAPPED, None), "Dominik": (UNMAPPED, None)}


def test_an_existing_decision_for_the_label_is_kept(episode, transcript):
    credit(episode, "Johannes")
    dominik = credit(episode, "Dominik")
    transcript.apply_known_speaker_suggestions(smooth=False)
    transcript.speaker_mappings.filter(speaker_label="Johannes").update(contributor=dominik, review_state="stale")
    transcript.speaker_mappings.filter(speaker_label="Dominik").update(review_state="stale")

    transcript.sync_speaker_mappings()

    assert rows(transcript) == {"Johannes": ("stale", dominik.pk), "Dominik": (APPROVED, dominik.pk)}


def test_a_renamed_contributor_is_not_taken_for_the_guest_without_a_voice_sample(episode, transcript):
    speakers = {
        "summary": {
            "known_speakers": ["Johannes"],
            "raw_diarization_labels": {"S0": {"speaker": "Johannes"}, "S1": {"speaker": None}},
        },
        "segments": [
            {"start": 10.0, "speaker": "Johannes", "speaker_uncertain": False, "raw_diarization_speaker": "S0"},
            {"start": 12.5, "speaker": None, "speaker_uncertain": True, "raw_diarization_speaker": "S1"},
        ],
    }
    transcript._write_speakers_data(speakers)
    transcript.save()
    johannes = credit(episode, "Johannes")
    transcript.apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes", "", ""]
    rename(johannes, "Johannes Beispiel")

    # Nobody is credited for the other voice yet, so it stays without a name.
    Transcript.objects.get(pk=transcript.pk).apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes Beispiel", "", ""]

    credit(episode, "Gast")
    Transcript.objects.get(pk=transcript.pk).apply_known_speaker_suggestions(smooth=False)
    assert public_speakers(transcript, episode) == ["Johannes Beispiel", "Gast", ""]


def test_the_other_of_two_contributors_with_a_sent_name_is_not_named(episode, transcript):
    credit(episode, "Johannes", "johannes-1")
    credit(episode, "Johannes", "johannes-2")
    assert services.resolve_unreferenced_contributor_name(transcript, {"Johannes"}) is None


def test_command_assigns_stored_names(episode, stored_before):
    johannes = credit(episode, "Johannes")
    counts = "transcripts=1 assigned=1 current=0 ambiguous=0 kept=0 unmatched=1 failed=0\n"

    assert assign_stored("--dry-run") == counts + "dry run, nothing written\n"
    assert rows(stored_before) == {}

    assert assign_stored() == counts
    assert rows(stored_before) == {"Johannes": (APPROVED, johannes.pk), "Dominik": (UNMAPPED, None)}
    assert "assigned=0 current=1 " in assign_stored()
    rename(johannes, "Johannes Beispiel")
    assert public_speakers(stored_before, episode) == ["Johannes Beispiel", "", ""]


def test_command_leaves_out_and_counts_ambiguous_names(episode, stored_before):
    credit(episode, "Johannes", "johannes-1")
    credit(episode, "Johannes", "johannes-2")
    output = assign_stored()
    assert f"transcript {stored_before.pk}: ambiguous=1 kept=0\n" in output
    assert "assigned=0 current=0 ambiguous=1 kept=0 unmatched=1 failed=0" in output
    assert "Johannes" not in output
    assert rows(stored_before) == {"Johannes": (UNMAPPED, None), "Dominik": (UNMAPPED, None)}


@pytest.mark.parametrize("fault", ["missing", "not UTF-8", "storage error"])
def test_command_leaves_a_transcript_with_a_bad_file_alone(episode, stored_before, fault, monkeypatch):
    johannes = credit(episode, "Johannes")
    assign_stored()
    healthy = make_transcript(create_audio(), podlove=copy.deepcopy(PODLOVE))
    storage = stored_before.podlove.storage
    if fault == "missing":
        storage.delete(stored_before.podlove.name)
    elif fault == "not UTF-8":
        with storage.open(stored_before.vtt.name, "wb") as file:
            file.write(b"\xff\xfe")
    else:
        exists = FileSystemStorage.exists

        def broken(self, name):
            if name == stored_before.podlove.name:
                raise RuntimeError("private detail")
            return exists(self, name)

        monkeypatch.setattr(FileSystemStorage, "exists", broken)
    out = StringIO()
    with pytest.raises(CommandError, match="1 transcript"):
        call_command("assign_transcript_speakers", stdout=out, stderr=out)
    assert f"transcript {stored_before.pk}: failed (" in out.getvalue()
    assert "private detail" not in out.getvalue()
    assert "transcripts=2 " in out.getvalue()
    assert healthy.pk > stored_before.pk
    assert rows(stored_before)["Johannes"] == (APPROVED, johannes.pk)


def test_a_name_given_again_after_a_rename_belongs_to_the_same_person(episode, transcript):
    johannes = credit(episode, "Johannes")
    transcript.apply_known_speaker_suggestions(smooth=False)
    for decision, shown in (({"action": "reject", "speaker": ""}, ""), (None, "Johannes Beispiel")):
        transcript = Transcript.objects.get(pk=transcript.pk)
        transcript.save_known_speaker_editor_decisions({0: decision})
        transcript.apply_known_speaker_suggestions(smooth=False)
        rename(johannes, "Johannes Beispiel")
        assert public_speakers(transcript, episode) == [shown, "", ""]


def test_a_former_name_someone_else_has_now_names_no_guest(episode, transcript):
    johannes = credit(episode, "Johannes")
    transcript.apply_known_speaker_suggestions(smooth=False)
    rename(johannes, "Johannes Beispiel")
    credit(episode, "Johannes", "johannes-2")
    credit(episode, "Gast")
    assert services.resolve_unreferenced_contributor_name(transcript, {"Johannes"}) is None


def test_a_sent_name_nobody_has_any_more_names_no_guest(episode, transcript):
    """Renamed between recognition and applying: the missing name may be the only contributor's."""
    credit(episode, "Johannes Beispiel")
    assert services.resolve_unreferenced_contributor_name(transcript, {"Johannes"}) is None
    assert services.resolve_unreferenced_contributor_name(transcript, set()) == "Johannes Beispiel"


def test_a_sent_name_of_someone_no_longer_credited_names_no_guest(episode, transcript):
    johannes = credit(episode, "Johannes")
    transcript.apply_known_speaker_suggestions(smooth=False)
    credit(episode, "Gast")
    assert services.resolve_unreferenced_contributor_name(transcript, {"Johannes"}) == "Gast"
    EpisodeContributor.objects.filter(contributor=johannes).delete()
    assert services.resolve_unreferenced_contributor_name(transcript, {"Johannes"}) is None
