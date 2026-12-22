"""Source-range voice samples need a new approval once their audio file changes."""

from datetime import timedelta

import pytest
from django.core.files.base import ContentFile
from django.db import transaction
from django.urls import reverse

from cast.models import Audio, Contributor
from cast.models.contributors import ContributorVoiceReference
from cast.voxhelm.service import build_known_speaker_reference_entry
from tests.api.editor_audio_update_helpers import oga_upload

pytestmark = pytest.mark.django_db

Status = ContributorVoiceReference.Status


@pytest.fixture
def stored_audio(audio):
    Audio.objects.filter(pk=audio.pk).update(duration=timedelta(hours=1))
    return Audio.objects.get(pk=audio.pk)


@pytest.fixture
def contributor():
    return Contributor.objects.create(display_name="Synthetic speaker", slug="synthetic-speaker")


@pytest.fixture
def make_range(stored_audio, contributor):
    def make(status=Status.APPROVED, audio=stored_audio):
        return ContributorVoiceReference.objects.create(
            contributor=contributor,
            source_audio=audio,
            start_seconds="10",
            end_seconds="20",
            status=status,
            consent_confirmed=True,
        )

    return make


def replace_file(audio, name="m4a", **save_kwargs):
    setattr(audio, name, ContentFile(b"new cut", name=f"new-cut.{name}"))
    audio.save(duration=False, cache_file_sizes=False, **save_kwargs)


def current_status(reference):
    reference.refresh_from_db()
    return reference.status


def test_replaced_file_needs_new_approval_before_recognition(stored_audio, contributor, make_range, settings):
    settings.MEDIA_URL = "https://media.example.com/"
    reference = make_range()
    assert build_known_speaker_reference_entry(reference) is not None

    replace_file(stored_audio)

    assert current_status(reference) == Status.PENDING
    assert reference.consent_confirmed is True
    usable = ContributorVoiceReference.objects.usable_known_speaker().filter(contributor=contributor)
    assert not usable.exists()

    reference.status = Status.APPROVED
    reference.save()
    stored_audio.title = "Only the title"
    stored_audio.save()
    assert usable.get() == reference


@pytest.mark.parametrize("save_kwargs", [{}, {"update_fields": ["m4a"]}])
def test_overwriting_storage_keeps_the_name_but_needs_approval(stored_audio, make_range, mocker, save_kwargs):
    reference = make_range()
    old_name = stored_audio.m4a.name
    mocker.patch.object(stored_audio.m4a.storage, "save", return_value=old_name)

    replace_file(stored_audio, **save_kwargs)

    assert Audio.objects.get(pk=stored_audio.pk).m4a.name == old_name
    assert current_status(reference) == Status.PENDING


@pytest.mark.parametrize(
    "name, expected",
    [
        ("mp3", Status.PENDING),  # sent to Voxhelm instead of the M4A from now on
        ("opus", Status.APPROVED),  # an additional format; Voxhelm still gets the M4A
    ],
)
def test_added_format(stored_audio, make_range, name, expected):
    reference = make_range()
    replace_file(stored_audio, name)
    assert current_status(reference) == expected


def test_replaced_secondary_format_needs_approval(stored_audio, make_range):
    replace_file(stored_audio, "opus")
    reference = make_range()
    replace_file(stored_audio, "opus")
    assert current_status(reference) == Status.PENDING


def test_removed_source_file_needs_approval(stored_audio, make_range):
    reference = make_range()
    stored_audio.m4a = ""
    stored_audio.save()
    assert current_status(reference) == Status.PENDING


def test_unwritten_file_change_keeps_approval(stored_audio, make_range):
    reference = make_range()
    stored_audio.m4a = "cast_audio/elsewhere.m4a"
    stored_audio.save(update_fields=["title"])
    deferred = Audio.objects.only("title").get(pk=stored_audio.pk)
    deferred.save()
    assert current_status(reference) == Status.APPROVED


def test_only_approved_ranges_of_this_audio_change(stored_audio, contributor, make_range, user):
    other_audio = Audio.objects.create(user=user, title="Other")
    unaffected = [make_range(Status.DISABLED), make_range(Status.REJECTED), make_range(audio=other_audio)]
    unaffected.append(
        ContributorVoiceReference.objects.create(
            contributor=contributor,
            source_audio=stored_audio,
            clip=ContentFile(b"RIFF....WAVEfmt ", name="voice.wav"),
            status=Status.APPROVED,
            consent_confirmed=True,
        )
    )
    before = [reference.status for reference in unaffected]

    replace_file(stored_audio)

    assert [current_status(reference) for reference in unaffected] == before
    assert stored_audio.voice_samples_to_review == 0


def test_rolled_back_replacement_keeps_approval(stored_audio, make_range):
    reference = make_range()
    with pytest.raises(RuntimeError), transaction.atomic():
        replace_file(stored_audio)
        raise RuntimeError
    assert current_status(reference) == Status.APPROVED


def test_audio_with_a_chosen_primary_key_can_be_created(user):
    audio = Audio(pk=987654, user=user, title="Chosen key")
    audio.save()
    assert Audio.objects.get(pk=987654).title == "Chosen key"


def test_wagtail_edit_reports_samples_to_approve(admin_client, stored_audio, make_range, m4a_audio):
    references = [make_range(), make_range()]
    url = reverse("castaudio:edit", args=(stored_audio.pk,))
    m4a_audio.seek(0)

    response = admin_client.post(url, {"title": "New cut", "m4a": m4a_audio}, follow=True)

    assert [current_status(reference) for reference in references] == [Status.PENDING] * 2
    assert "2 approved voice samples cut from it are pending again" in response.text

    response = admin_client.post(url, {"title": "Only the title"}, follow=True)
    assert "Audio file &#x27;Only the title&#x27; updated" in response.text
    assert "voice sample" not in response.text


def contributor_form_data(response, reference, **changes):
    """What a browser submits for the opened contributor page."""
    form = response.context["form"]
    data = {
        "display_name": "Synthetic speaker",
        "slug": "synthetic-speaker",
        "visible": "on",
        "default_role": "guest",
        "voice_sample_evidence": form["voice_sample_evidence"].value(),
        "voice_references-0-id": str(reference.pk),
        "voice_references-0-source_audio": str(reference.source_audio_id),
        "voice_references-0-start_seconds": "10",
        "voice_references-0-end_seconds": "20",
        "voice_references-0-status": form.formsets["voice_references"].forms[0]["status"].value(),
        "voice_references-0-consent_confirmed": "on",
        "voice_references-0-ORDER": "1",
    }
    for formset, count in (("links", 0), ("voice_references", 1)):
        data |= {
            f"{formset}-TOTAL_FORMS": str(count),
            f"{formset}-INITIAL_FORMS": str(count),
            f"{formset}-MIN_NUM_FORMS": "0",
            f"{formset}-MAX_NUM_FORMS": "1000",
        }
    return data | changes


@pytest.fixture
def contributor_url(contributor):
    return reverse(Contributor.snippet_viewset.get_url_name("edit"), args=(contributor.pk,))


@pytest.mark.parametrize("opened_with", [Status.APPROVED, Status.PENDING])
def test_page_opened_before_replacement_cannot_approve(
    admin_client, stored_audio, contributor, contributor_url, make_range, opened_with
):
    reference = make_range(opened_with)
    opened = admin_client.get(contributor_url)
    assert 'name="voice_sample_evidence"' in opened.text
    replace_file(stored_audio)

    changes = {"short_bio": "New biography", "voice_references-0-status": Status.APPROVED.value}
    refused = admin_client.post(contributor_url, contributor_form_data(opened, reference, **changes))

    assert refused.status_code == 200
    assert "changed since you opened this page" in refused.text
    assert current_status(reference) == Status.PENDING

    # The refused page shows the current state: saving it keeps the sample pending ...
    data = contributor_form_data(refused, reference, short_bio="New biography")
    assert data["voice_references-0-status"] == Status.PENDING
    assert admin_client.post(contributor_url, data).status_code == 302
    contributor.refresh_from_db()
    assert contributor.short_bio == "New biography"
    assert current_status(reference) == Status.PENDING

    # ... and choosing "approved" there is the new approval.
    data["voice_references-0-status"] = Status.APPROVED.value
    assert admin_client.post(contributor_url, data).status_code == 302
    assert current_status(reference) == Status.APPROVED


def test_outdated_page_does_not_offer_an_approval_given_meanwhile(
    admin_client, stored_audio, contributor_url, make_range
):
    reference = make_range()
    opened = admin_client.get(contributor_url)
    replace_file(stored_audio)
    ContributorVoiceReference.objects.filter(pk=reference.pk).update(
        status=Status.APPROVED, start_seconds="30", end_seconds="40"
    )

    refused = admin_client.post(contributor_url, contributor_form_data(opened, reference))

    assert "changed since you opened this page" in refused.text
    assert refused.context["form"].formsets["voice_references"].forms[0]["status"].value() == Status.PENDING
    reference.refresh_from_db()
    assert (reference.status, reference.start_seconds) == (Status.APPROVED, 30)


def test_unchanged_sample_keeps_its_approval(admin_client, contributor_url, make_range):
    reference = make_range()
    data = contributor_form_data(admin_client.get(contributor_url), reference, short_bio="New biography")
    assert admin_client.post(contributor_url, data).status_code == 302
    assert current_status(reference) == Status.APPROVED


def test_page_opened_before_replacement_can_remove_the_sample(admin_client, stored_audio, contributor_url, make_range):
    reference = make_range()
    opened = admin_client.get(contributor_url)
    replace_file(stored_audio)
    data = contributor_form_data(opened, reference, **{"voice_references-0-DELETE": "1"})
    assert admin_client.post(contributor_url, data).status_code == 302
    assert not ContributorVoiceReference.objects.filter(pk=reference.pk).exists()


@pytest.mark.parametrize("evidence", ["", "[]", "{"])
def test_submission_without_page_evidence_is_saved(admin_client, contributor_url, make_range, evidence):
    reference = make_range(Status.PENDING)
    data = contributor_form_data(
        admin_client.get(contributor_url),
        reference,
        voice_sample_evidence=evidence,
        **{"voice_references-0-status": Status.APPROVED.value},
    )
    assert admin_client.post(contributor_url, data).status_code == 302
    assert current_status(reference) == Status.APPROVED


def test_editor_api_replacement_needs_approval(api_client, admin_user, stored_audio, make_range, mocker):
    replace_file(stored_audio, "oga")
    reference = make_range()
    mocker.patch.object(Audio, "_get_audio_duration", return_value=timedelta(hours=1))
    api_client.force_authenticate(user=admin_user)

    response = api_client.patch(
        reverse("cast:api:editor_media_audio_detail", kwargs={"pk": stored_audio.pk}),
        {"oga": oga_upload()},
        format="multipart",
    )

    assert response.status_code == 200, response.content
    assert current_status(reference) == Status.PENDING
