from datetime import timedelta

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from cast.models import Contributor, ContributorLink, Episode, EpisodeContributor
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def contributor():
    return Contributor.objects.create(display_name="Anna", slug="anna")


@pytest.fixture
def link(contributor):
    return ContributorLink.objects.create(contributor=contributor, url="https://example.org/anna")


@pytest.fixture
def draft(episode, contributor, link):
    """An episode whose assignment exists only in its latest revision."""
    episode.contributor_assignments.add(EpisodeContributor(contributor=contributor, link=link))
    episode.save_revision()
    return episode


def load_draft(episode):
    return Episode.objects.get(pk=episode.pk).get_latest_revision_as_object()


def assert_draft_opens(episode, admin_client):
    for view in ("edit", "view_draft"):
        assert admin_client.get(reverse(f"wagtailadmin_pages:{view}", args=(episode.pk,))).status_code == 200


def test_draft_keeps_existing_references(draft, contributor, link):
    [assignment] = load_draft(draft).contributor_assignments.all()
    assert (assignment.contributor, assignment.link) == (contributor, link)


def test_draft_drops_assignment_of_deleted_contributor(draft, contributor, admin_client):
    contributor.delete()
    assert list(load_draft(draft).contributor_assignments.all()) == []
    assert_draft_opens(draft, admin_client)


def test_draft_clears_deleted_link(draft, contributor, link, admin_client):
    link.delete()
    [assignment] = load_draft(draft).contributor_assignments.all()
    assert (assignment.contributor, assignment.link) == (contributor, None)
    assert_draft_opens(draft, admin_client)


def test_history_can_restore_older_revision(episode, contributor, admin_client):
    old = episode.save_revision()
    episode.contributor_assignments.add(EpisodeContributor(contributor=contributor))
    episode.save_revision()
    contributor.delete()
    url = reverse("wagtailadmin_pages:revisions_revert", args=(episode.pk, old.pk))
    assert admin_client.get(url).status_code == 200


def test_scheduled_publishing_continues_after_contributor_deletion(draft, contributor, blog):
    now = timezone.now()
    other = PostFactory(owner=blog.owner, parent=blog, title="other", slug="other", live=False)
    update = load_draft(draft)
    update.title = "scheduled update"
    update.save_revision(approved_go_live_at=now - timedelta(minutes=2))
    other.save_revision(approved_go_live_at=now - timedelta(minutes=1))
    contributor.delete()

    call_command("publish_scheduled")

    episode = Episode.objects.get(pk=draft.pk)
    assert (episode.title, episode.live) == ("scheduled update", True)
    assert not episode.contributor_assignments.exists()
    other.refresh_from_db()
    assert other.live


@pytest.fixture
def contributor_form_data(contributor, link):
    data = {
        "display_name": "Anna B.",
        "slug": contributor.slug,
        "visible": "on",
        "default_role": "guest",
        "short_bio": "",
        "transcript_variants": "",
        "links-TOTAL_FORMS": "2",
        "links-INITIAL_FORMS": "1",
        "links-MIN_NUM_FORMS": "0",
        "links-MAX_NUM_FORMS": "1000",
        "links-0-id": str(link.pk),
        "links-0-service": "website",
        "links-0-url": link.url,
        "links-0-ORDER": "1",
        "links-0-DELETE": "1",
        # A link that was added and removed again before saving.
        "links-1-id": "",
        "links-1-service": "website",
        "links-1-url": "https://example.org/new",
        "links-1-ORDER": "2",
        "links-1-DELETE": "1",
        "voice_references-TOTAL_FORMS": "0",
        "voice_references-INITIAL_FORMS": "0",
        "voice_references-MIN_NUM_FORMS": "0",
        "voice_references-MAX_NUM_FORMS": "1000",
    }
    return reverse("wagtailsnippets_cast_contributor:edit", args=(contributor.pk,)), data


def test_used_link_cannot_be_removed(episode, contributor, link, admin_client, contributor_form_data):
    url, data = contributor_form_data
    EpisodeContributor.objects.create(episode=episode, contributor=contributor, link=link)

    response = admin_client.post(url, data)

    assert response.status_code == 200
    form = response.context["form"]
    [error] = form.non_field_errors()
    assert link.url in error
    assert episode.title in error
    assert error in response.content.decode()
    # The other input survives, and the link is shown again instead of staying removed.
    assert form["display_name"].value() == "Anna B."
    assert [link_form["DELETE"].value() for link_form in form.formsets["links"].forms] == ["", "1"]
    assert ContributorLink.objects.filter(pk=link.pk).exists()


def test_used_link_error_hides_titles_of_inaccessible_episodes(
    episode, contributor, link, admin_client, contributor_form_data, mocker
):
    url, data = contributor_form_data
    EpisodeContributor.objects.create(episode=episode, contributor=contributor, link=link)
    mocker.patch("wagtail.models.PagePermissionTester.can_edit", return_value=False)

    [error] = admin_client.post(url, data).context["form"].non_field_errors()

    assert episode.title not in error
    assert "an episode you cannot edit" in error


def test_unused_link_can_be_removed(episode, contributor, link, admin_client, contributor_form_data):
    url, data = contributor_form_data
    # An assignment without a link must not count as a use of the unsaved second link.
    EpisodeContributor.objects.create(episode=episode, contributor=contributor)

    assert admin_client.post(url, data).status_code == 302

    contributor.refresh_from_db()
    assert contributor.display_name == "Anna B."
    assert not contributor.links.exists()


def test_invalid_link_is_reported_before_the_use_check(
    episode, contributor, link, admin_client, contributor_form_data
):
    url, data = contributor_form_data
    EpisodeContributor.objects.create(episode=episode, contributor=contributor, link=link)
    data |= {"links-1-url": "not a url", "links-1-DELETE": ""}

    form = admin_client.post(url, data).context["form"]

    assert form.non_field_errors() == []
    assert any(form.formsets["links"].errors)
