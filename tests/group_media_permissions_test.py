"""Assigning the permissions of audio, video, transcripts and covers in Wagtail's group form."""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.urls import reverse
from wagtail.models import Collection, GroupCollectionPermission

from cast.forms import GroupAudioPermissionFormSet, GroupTranscriptPermissionFormSet, GroupVideoPermissionFormSet

MEDIA_TYPES = {
    "audio": ("castaudio:chooser", ["add_audio", "change_audio", "choose_audio"]),
    "video": ("castvideo:chooser", ["add_video", "change_video", "choose_video"]),
    "transcript": (
        "cast-transcript:chooser",
        ["add_transcript", "change_transcript", "choose_transcript", "delete_transcript"],
    ),
}


@pytest.fixture
def editors(db):
    group = Group.objects.create(name="Newsroom")
    group.permissions.add(Permission.objects.get(codename="access_admin", content_type__app_label="wagtailadmin"))
    return group


@pytest.fixture
def editor(editors):
    user = get_user_model().objects.create_user(username="newsroom-editor", password="password")
    user.groups.add(editors)
    return user


@pytest.fixture
def superuser(db):
    return get_user_model().objects.create_superuser(username="root", email="root@example.org", password="password")


def group_form_data(client, group):
    """What the browser would send for the unchanged group form."""
    context = client.get(reverse("wagtailusers_groups:edit", args=(group.pk,))).context
    data = {"name": group.name, "permissions": [str(pk) for pk in group.permissions.values_list("pk", flat=True)]}
    for panel in context["permission_panels"]:
        if not hasattr(panel, "management_form"):
            continue  # the settings per site are a plain form with nothing ticked here
        data[f"{panel.prefix}-TOTAL_FORMS"] = panel.total_form_count()
        data[f"{panel.prefix}-INITIAL_FORMS"] = panel.initial_form_count()
        for form in panel.initial_forms:
            if "collection" in form.initial:
                data[f"{form.prefix}-collection"] = form.initial["collection"].pk
                data[f"{form.prefix}-permissions"] = [permission.pk for permission in form.initial["permissions"]]
    return data


def save_group(client, group, data):
    response = client.post(reverse("wagtailusers_groups:edit", args=(group.pk,)), data)
    assert response.status_code == 302, response.context["form"].errors


def cast_permissions(group):
    return set(
        GroupCollectionPermission.objects.filter(group=group, permission__content_type__app_label="cast").values_list(
            "permission__codename", "collection__name"
        )
    )


@pytest.mark.parametrize("media_type", MEDIA_TYPES)
def test_group_form_gives_editors_access_to_the_chooser(client, superuser, editors, editor, media_type):
    url_name, codenames = MEDIA_TYPES[media_type]
    chooser_url = reverse(url_name)
    xhr = {"X-Requested-With": "XMLHttpRequest"}
    client.force_login(editor)
    assert client.get(chooser_url, headers=xhr).status_code == 403

    client.force_login(superuser)
    data = group_form_data(client, editors)
    prefix = f"{media_type}_permissions"
    root = Collection.get_first_root_node()
    data[f"{prefix}-TOTAL_FORMS"] = 1
    data[f"{prefix}-0-collection"] = root.pk
    data[f"{prefix}-0-permissions"] = [
        Permission.objects.get(codename=f"choose_{media_type}", content_type__app_label="cast").pk
    ]
    save_group(client, editors, data)

    assert cast_permissions(editors) == {(f"choose_{media_type}", root.name)}
    client.force_login(editor)
    assert client.get(chooser_url, headers=xhr).status_code == 200
    for other, (other_url, _codenames) in MEDIA_TYPES.items():
        if other != media_type:
            assert client.get(reverse(other_url), headers=xhr).status_code == 403


@pytest.mark.parametrize("media_type", MEDIA_TYPES)
def test_group_permission_without_collection_gives_no_access(client, editors, editor, media_type):
    url_name, codenames = MEDIA_TYPES[media_type]
    editors.permissions.add(*Permission.objects.filter(codename__in=codenames, content_type__app_label="cast"))
    client.force_login(editor)
    assert client.get(reverse(url_name), headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 403


def test_saving_the_group_form_unchanged_keeps_all_permissions(client, superuser, editors):
    collection = Collection.get_first_root_node().add_child(instance=Collection(name="Interviews"))
    for _url_name, codenames in MEDIA_TYPES.values():
        for permission in Permission.objects.filter(codename__in=codenames, content_type__app_label="cast"):
            GroupCollectionPermission.objects.create(group=editors, collection=collection, permission=permission)
    # Only code and the Django admin assign this one. It has no effect, but is not ours to delete.
    GroupCollectionPermission.objects.create(
        group=editors, collection=collection, permission=Permission.objects.get(codename="delete_audio")
    )
    before = cast_permissions(editors)
    assert len(before) == 11

    client.force_login(superuser)
    save_group(client, editors, group_form_data(client, editors))

    assert cast_permissions(editors) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "formset_class", [GroupAudioPermissionFormSet, GroupVideoPermissionFormSet, GroupTranscriptPermissionFormSet]
)
def test_column_heads_match_the_checkboxes(formset_class):
    """The template takes the heads from the labels and the checkboxes from the database."""
    formset = formset_class()
    checkboxes = [str(label) for _value, label in formset.empty_form.fields["permissions"].choices]
    assert checkboxes == [str(long_label) for _codename, _short_label, long_label in formset.permission_types]


def test_group_form_offers_the_upload_of_podcast_covers(client, superuser, editors, editor):
    create_url = reverse("cast_artwork_chooser:create")
    xhr = {"X-Requested-With": "XMLHttpRequest"}
    client.force_login(editor)
    assert client.get(create_url, headers=xhr).status_code == 403

    client.force_login(superuser)
    data = group_form_data(client, editors)
    permission = Permission.objects.get(codename="add_itunesartwork", content_type__app_label="cast")
    data["permissions"].append(str(permission.pk))
    save_group(client, editors, data)

    assert permission in editors.permissions.all()
    client.force_login(editor)
    assert client.get(create_url, headers=xhr).status_code == 200
