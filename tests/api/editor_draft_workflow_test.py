"""Posts and episodes share one draft workflow; only names and metadata differ."""

import pytest
from django.urls import reverse
from django.utils import timezone

from cast.models import Episode, Post
from tests.api.editor_posts_helpers import grant_wagtail_admin_access, page_permission_user
from tests.factories import UserFactory

pytestmark = pytest.mark.django_db

OVERVIEW = [{"type": "paragraph", "value": "<p>Text</p>"}]


def admin_with(*codenames):
    user = page_permission_user(codenames=codenames)
    grant_wagtail_admin_access(user)
    return user


class DraftKind:
    def __init__(self, noun, parent):
        self.noun = noun
        self.parent = parent

    def url(self, action, **kwargs):
        return reverse(f"cast:api:editor_{self.noun}_{action}", kwargs=kwargs or None)

    def payload(self, **overrides):
        return {"parent": {"id": self.parent.pk}, "title": "Draft", "slug": "draft", "overview": OVERVIEW} | overrides


@pytest.fixture(params=["post", "episode"])
def kind(request):
    return DraftKind(request.param, request.getfixturevalue("blog" if request.param == "post" else "podcast"))


@pytest.fixture
def draft(kind, api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    response = api_client.post(kind.url("create"), kind.payload(), format="json")
    assert response.status_code == 201, response.content
    return response.json()


def test_create_and_patch_refuse_publishing(kind, draft, api_client):
    expected = [{"code": "unsupported", "message": "Publishing is not available in this API version."}]
    created = api_client.post(kind.url("create"), kind.payload(slug="other", publish=True), format="json")
    patched = api_client.patch(
        kind.url("detail", pk=draft["id"]),
        {"base_revision_id": draft["latest_revision_id"], "publish": True},
        format="json",
    )
    for response in (created, patched):
        assert response.status_code == 400
        assert response.json()["errors"] == {"publish": expected}


def test_create_names_the_page_type_when_adding_is_forbidden(kind, api_client):
    api_client.force_authenticate(user=admin_with("change_page"))
    response = api_client.post(kind.url("create"), kind.payload(), format="json")
    assert response.status_code == 403
    assert response.json()["detail"] == f"You cannot add {kind.noun}s under this page."
    assert response.json()["parent_id"] == kind.parent.pk


def test_create_uses_the_title_slug_and_writes_page_and_revision_alike(kind, api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    visible_date = timezone.now().replace(microsecond=0)
    response = api_client.post(
        kind.url("create"),
        {
            "parent": {"id": kind.parent.pk},
            "title": "Named by title",
            "overview": OVERVIEW,
            "tags": ["one"],
            "visible_date": visible_date.isoformat(),
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    page = Post.objects.get(pk=response.json()["id"]).specific
    assert type(page) is (Post if kind.noun == "post" else Episode)
    for version in (page, page.get_latest_revision_as_object()):
        assert version.slug == "named-by-title"
        assert version.visible_date == visible_date
        assert [tag.name for tag in version.tags.all()] == ["one"]
        assert version.owner == admin_user
        assert version.live is False


def test_patch_requires_a_change_and_the_current_revision(kind, draft, api_client):
    url = kind.url("detail", pk=draft["id"])
    empty = api_client.patch(url, {"base_revision_id": draft["latest_revision_id"]}, format="json")
    assert empty.status_code == 400
    assert empty.json()["errors"]["non_field_errors"][0]["message"] == "Provide at least one field to update."

    stale = api_client.patch(url, {"base_revision_id": draft["latest_revision_id"] + 1, "title": "No"}, format="json")
    assert stale.status_code == 409
    assert stale.json()["current_revision_id"] == draft["latest_revision_id"]


def test_draft_only_patch_names_the_live_page_type(kind, draft, api_client):
    published = api_client.post(kind.url("publish", pk=draft["id"]), {}, format="json")
    if kind.noun == "episode":
        # An episode without audio cannot go live, whichever endpoint publishes it.
        assert published.status_code == 400
        Post.objects.filter(pk=draft["id"]).update(live=True)
    else:
        assert published.status_code == 200, published.content
    response = api_client.patch(
        kind.url("detail", pk=draft["id"]),
        {"base_revision_id": draft["latest_revision_id"], "title": "No", "require_unpublished": True},
        format="json",
    )
    assert response.status_code == 409
    assert response.json() == {
        "code": "published_post",
        "detail": f"This {kind.noun} is already live; the requested draft-only update was refused.",
    }


def test_detail_publish_and_preview_name_a_missing_page(kind, api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    responses = [
        api_client.get(kind.url("detail", pk=999999)),
        api_client.get(kind.url("preview", pk=999999)),
        api_client.post(kind.url("publish", pk=999999), {}, format="json"),
    ]
    for response in responses:
        assert response.status_code == 404
        assert response.json()["detail"] == f"{kind.noun.capitalize()} not found."


def test_detail_publish_and_preview_refuse_a_reader(kind, draft, api_client):
    api_client.force_authenticate(user=admin_with("add_page"))
    denied = {
        "view": api_client.get(kind.url("detail", pk=draft["id"])),
        "edit": api_client.patch(
            kind.url("detail", pk=draft["id"]),
            {"base_revision_id": draft["latest_revision_id"], "title": "No"},
            format="json",
        ),
        "preview": api_client.get(kind.url("preview", pk=draft["id"])),
        "publish": api_client.post(kind.url("publish", pk=draft["id"]), {}, format="json"),
    }
    for action, response in denied.items():
        assert response.status_code == 403
        assert response.json()["detail"] == f"You cannot {action} this draft."


def test_posts_and_episodes_need_wagtail_admin_access(kind, api_client):
    api_client.force_authenticate(user=UserFactory())
    assert api_client.post(kind.url("create"), kind.payload(), format="json").status_code == 403


def test_episode_lookup_by_slug_is_not_offered(api_client, podcast, admin_user):
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_episode_create")
    assert api_client.get(url, {"parent": podcast.pk, "slug": "draft"}).status_code == 405


def test_episode_endpoints_refuse_a_plain_post_before_reading_the_request(api_client, post, admin_user):
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_episode_publish", kwargs={"pk": post.pk})
    response = api_client.post(url, {}, format="json", headers={"If-Match": "malformed"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Episode not found."


def test_post_endpoint_ignores_episode_metadata(api_client, podcast, admin_user):
    """The post endpoint also edits episodes, but only their shared fields."""
    api_client.force_authenticate(user=admin_user)
    kind = DraftKind("episode", podcast)
    created = api_client.post(kind.url("create"), kind.payload(keywords="kept"), format="json").json()
    response = api_client.patch(
        reverse("cast:api:editor_post_detail", kwargs={"pk": created["id"]}),
        {"base_revision_id": created["latest_revision_id"], "title": "Changed", "keywords": "ignored"},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert "keywords" not in response.json()
    draft = Post.objects.get(pk=created["id"]).specific.get_latest_revision_as_object()
    assert (draft.title, draft.keywords) == ("Changed", "kept")
