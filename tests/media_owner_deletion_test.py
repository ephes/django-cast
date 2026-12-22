"""Audio and video outlive the account that uploaded them."""

import pytest
from django.contrib.admin.sites import site as admin_site
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory
from django.urls import reverse
from wagtail.models import Collection, GroupCollectionPermission

from cast.devdata import create_transcript
from cast.media_permissions import audio_permission_policy, video_permission_policy
from cast.models import Audio, ChapterMark, Episode, Transcript, Video

pytestmark = pytest.mark.django_db

POLICIES = {Audio: audio_permission_policy, Video: video_permission_policy}
NAMESPACES = {Audio: "castaudio", Video: "castvideo"}


@pytest.fixture
def other_user(db):
    return get_user_model().objects.create_superuser("other", "other@example.com", "password")


@pytest.fixture(params=[Audio, Video], ids=["audio", "video"])
def orphan(request, other_user):
    """A media row whose owner was deleted."""
    media = request.getfixturevalue(request.param._meta.model_name)
    media.user.delete()
    media.refresh_from_db()
    return media


def media_editor(model, user, codenames):
    group = user.groups.create(name=f"{model._meta.model_name} editors")
    group.permissions.add(Permission.objects.get(codename="access_admin"))
    for codename in codenames:
        GroupCollectionPermission.objects.create(
            group=group,
            collection=Collection.get_first_root_node(),
            permission=Permission.objects.get(
                codename=f"{codename}_{model._meta.model_name}", content_type__app_label="cast"
            ),
        )
    return get_user_model().objects.get(pk=user.pk)


def test_media_survives_the_deletion_of_its_owner(orphan):
    assert orphan.user is None


def test_deleting_an_account_in_the_admin_keeps_the_published_episode(client, episode, video, other_user):
    audio = episode.podcast_audio
    create_transcript(audio=audio)
    ChapterMark.objects.create(audio=audio, start="00:01:00", title="Intro")
    owner = audio.user
    # Pages keep their own owner rule; only the media belongs to the deleted account here.
    Episode.objects.filter(pk=episode.pk).update(owner=other_user)
    client.force_login(other_user)

    response = client.post(reverse("wagtailusers_users:delete", args=(owner.pk,)))

    assert response.status_code == 302
    assert not get_user_model().objects.filter(pk=owner.pk).exists()
    assert Episode.objects.get(pk=episode.pk).podcast_audio_id == audio.pk
    assert Transcript.objects.filter(audio=audio).exists()
    assert ChapterMark.objects.filter(audio=audio).exists()
    assert Audio.objects.get(pk=audio.pk).user is None
    assert Video.objects.get(pk=video.pk).user is None


def test_add_permission_does_not_open_ownerless_media(orphan, django_user_model):
    # "add" allows editing only what the user uploaded; ownerless media belongs to nobody.
    policy = POLICIES[type(orphan)]
    user = media_editor(type(orphan), django_user_model.objects.create_user("uploader"), ["add", "choose"])
    assert not policy.user_has_permission_for_instance(user, "change", orphan)
    assert not policy.user_has_permission_for_instance(user, "delete", orphan)
    assert not policy.instances_user_has_permission_for(user, "change").exists()
    assert policy.user_has_permission_for_instance(user, "choose", orphan)


def test_change_permission_still_edits_ownerless_media(client, orphan, django_user_model):
    user = media_editor(type(orphan), django_user_model.objects.create_user("editor"), ["add", "change", "choose"])
    client.force_login(user)
    namespace = NAMESPACES[type(orphan)]

    assert client.get(reverse(f"{namespace}:index")).status_code == 200
    assert client.get(reverse(f"{namespace}:chooser")).status_code == 200
    assert client.get(reverse(f"{namespace}:delete", args=(orphan.pk,))).status_code == 200
    url = reverse(f"{namespace}:edit", args=(orphan.pk,))
    assert client.get(url).status_code == 200
    response = client.post(url, {"title": "Renamed", "tags": "", "transcript_diarization_mode": "inherit"})

    assert response.status_code == 302
    orphan.refresh_from_db()
    assert (orphan.title, orphan.user) == ("Renamed", None)


def test_editor_api_lists_ownerless_media(api_client, orphan, other_user):
    api_client.force_authenticate(user=other_user)
    response = api_client.get(reverse(f"cast:api:editor_media_{orphan._meta.model_name}s"))
    assert response.status_code == 200
    assert orphan.pk in [item["id"] for item in response.json()["results"]]


def test_editor_api_updates_ownerless_audio(api_client, audio, other_user):
    audio.user.delete()
    api_client.force_authenticate(user=other_user)
    url = reverse("cast:api:editor_media_audio_detail", kwargs={"pk": audio.pk})
    assert api_client.get(url).status_code == 200
    assert api_client.patch(url, {"title": "Renamed"}, format="json").status_code == 200
    audio.refresh_from_db()
    assert (audio.title, audio.user) == ("Renamed", None)


def test_django_admin_accepts_media_without_owner(orphan, other_user):
    request = RequestFactory().get("/")
    request.user = other_user
    form_class = admin_site._registry[type(orphan)].get_form(request, orphan)
    assert not form_class.base_fields["user"].required
