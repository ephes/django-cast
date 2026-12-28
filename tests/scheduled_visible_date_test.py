"""A post published on schedule shows its go-live time unless somebody chose the date."""

import re
from datetime import datetime, timedelta, timezone

import feedparser
import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone as django_timezone

from cast.models import Episode, Post
from cast.wagtail_panels import VisibleDatePanel
from tests.factories import PostFactory

# In the past, so that the login of the test client stays valid while the clock is frozen.
CREATED = datetime(2026, 6, 9, 9, 30, 12, 345000, tzinfo=timezone.utc)
GO_LIVE = datetime(2026, 6, 16, 6, 0, tzinfo=timezone.utc)
CHOSEN = datetime(2026, 5, 17, 6, 0, 42, tzinfo=timezone.utc)
FORMAT = "%Y-%m-%d %H:%M"

pytestmark = pytest.mark.django_db


class Clock:
    def __init__(self) -> None:
        self.now = CREATED


@pytest.fixture
def clock(monkeypatch):
    """Freeze the time that drafts, forms and the publication see."""
    clock = Clock()
    monkeypatch.setattr("django.utils.timezone.now", lambda: clock.now)
    # The field took a reference to the real function when the model was defined.
    monkeypatch.setitem(Post._meta.get_field("visible_date").__dict__, "_get_default", lambda: clock.now)
    cache.clear()
    yield clock
    cache.clear()


def local(value: datetime) -> str:
    return django_timezone.localtime(value).strftime(FORMAT)


def rendered_dates(response) -> dict[str, str]:
    """Return the date inputs of the page editor as a browser would send them."""
    html = response.content.decode()
    data = {}
    for tag in re.findall(r"<input[^>]*>", html):
        name = re.search(r'name="((?:initial-)?visible_date)"', tag)
        if name:
            data[name[1]] = re.search(r'value="([^"]*)"', tag)[1]
    return data


def submit(client, url, page_data, **changes):
    """Open the editor, change some fields and send the form."""
    response = client.get(url)
    assert response.status_code == 200
    data = {**page_data, **rendered_dates(response), **changes}
    response = client.post(url, data)
    assert response.status_code == 302, response.context["form"].errors
    return response


@pytest.fixture
def draft_data(post_data_wagtail):
    data = dict(post_data_wagtail)
    del data["action-publish"], data["visible_date"]
    return data


@pytest.fixture
def episode_data(draft_data, podcast, audio):
    return {
        **draft_data,
        "podcast_audio": audio.pk,
        "explicit": 1,
        "contributor_assignments-TOTAL_FORMS": 0,
        "contributor_assignments-INITIAL_FORMS": 0,
    }


def add_url(parent, model="post") -> str:
    return reverse("wagtailadmin_pages:add", args=("cast", model, parent.pk))


def edit_url(page) -> str:
    return reverse("wagtailadmin_pages:edit", args=(page.pk,))


SCHEDULE = {"go_live_at": local(GO_LIVE), "action-publish": "action-publish"}


def publish_due(clock) -> None:
    clock.now = GO_LIVE + timedelta(minutes=4)
    call_command("publish_scheduled", verbosity=0)


def test_scheduled_episode_shows_its_go_live_time_everywhere(admin_client, podcast, episode_data, clock):
    submit(admin_client, add_url(podcast, "episode"), episode_data)
    episode = Episode.objects.get(slug="new-post")
    guid = episode.feed_guid
    clock.now += timedelta(hours=3)
    submit(admin_client, edit_url(episode), episode_data, **SCHEDULE)
    episode.refresh_from_db()
    assert not episode.live

    publish_due(clock)

    episode.refresh_from_db()
    assert episode.live
    assert episode.visible_date == GO_LIVE
    assert episode.feed_guid == guid
    assert episode.latest_revision.as_object().visible_date == GO_LIVE
    client = Client()
    shown = f'datetime="{django_timezone.localtime(GO_LIVE).isoformat()}"'
    assert shown in client.get(episode.get_url()).content.decode()
    assert shown in client.get(podcast.get_url()).content.decode()
    feed_url = reverse("cast:podcast_feed_rss", kwargs={"slug": podcast.slug, "audio_format": "m4a"})
    entry = feedparser.parse(client.get(feed_url).content).entries[0]
    assert datetime(*entry.published_parsed[:6], tzinfo=timezone.utc) == GO_LIVE
    assert entry.id == guid


@pytest.fixture
def scheduled_post(admin_client, blog, draft_data, clock):
    """A post that was created and scheduled without touching the date."""
    submit(admin_client, add_url(blog), draft_data)
    post = Post.objects.get(slug="new-post")
    submit(admin_client, edit_url(post), draft_data, **SCHEDULE)
    return post


def test_page_created_with_a_schedule_and_an_alias(admin_client, blog, draft_data, clock):
    submit(admin_client, add_url(blog), draft_data, **SCHEDULE)
    post = Post.objects.get(slug="new-post")
    alias = post.create_alias(update_slug="alias")
    publish_due(clock)
    post.refresh_from_db()
    alias.refresh_from_db()
    assert post.visible_date == alias.visible_date == GO_LIVE


@pytest.mark.parametrize("step", ["add", "edit"])
def test_date_chosen_by_an_editor_stays(admin_client, blog, draft_data, clock, step):
    chosen = {"visible_date": local(CHOSEN)}
    submit(admin_client, add_url(blog), draft_data, **(chosen if step == "add" else {}))
    post = Post.objects.get(slug="new-post")
    submit(admin_client, edit_url(post), draft_data, **(chosen if step == "edit" else {}))
    submit(admin_client, edit_url(post), draft_data, **SCHEDULE)
    publish_due(clock)
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == CHOSEN.replace(second=0)


def test_going_back_to_the_suggested_date_is_a_choice(admin_client, blog, draft_data, clock):
    submit(admin_client, add_url(blog), draft_data)
    post = Post.objects.get(slug="new-post")
    submit(admin_client, edit_url(post), draft_data, visible_date=local(CHOSEN))
    submit(admin_client, edit_url(post), draft_data, visible_date=local(CREATED))
    submit(admin_client, edit_url(post), draft_data, **SCHEDULE)
    publish_due(clock)
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == CREATED.replace(second=0, microsecond=0)


def test_date_of_unknown_origin_stays(blog, clock):
    # A draft from an earlier release, or one that site code created.
    post = PostFactory(
        parent=blog, owner=blog.owner, title="Old", slug="old", live=False, first_published_at=None, go_live_at=GO_LIVE
    )
    post.save_revision().publish()
    publish_due(clock)
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == CREATED


def test_date_set_by_code_stays(scheduled_post, clock):
    draft = scheduled_post.get_latest_revision_as_object()
    draft.visible_date = CHOSEN
    draft.save_revision().publish()
    publish_due(clock)
    scheduled_post.refresh_from_db()
    assert scheduled_post.live
    assert scheduled_post.visible_date == CHOSEN


@pytest.mark.parametrize(
    ("created", "changes", "expected"),
    [
        ({}, {"title": "Changed"}, GO_LIVE),
        ({"visible_date": CHOSEN.isoformat()}, {"title": "Changed"}, CHOSEN),
        ({}, {"visible_date": CHOSEN.isoformat()}, CHOSEN),
        ({}, {"visible_date": CREATED.isoformat()}, CREATED),
    ],
)
def test_editor_api_drafts(admin_client, api_client, admin_user, blog, draft_data, clock, created, changes, expected):
    api_client.force_authenticate(user=admin_user)
    payload = {"parent": {"id": blog.pk}, "title": "API", "slug": "new-post", "overview": [], **created}
    response = api_client.post(reverse("cast:api:editor_post_create"), payload, format="json")
    assert response.status_code == 201, response.content
    post = Post.objects.get(slug="new-post")
    payload = {"base_revision_id": response.json()["latest_revision_id"], **changes}
    response = api_client.patch(reverse("cast:api:editor_post_detail", kwargs={"pk": post.pk}), payload, format="json")
    assert response.status_code == 200, response.content
    submit(admin_client, edit_url(post), draft_data, **SCHEDULE)
    publish_due(clock)
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == expected


def test_publication_without_a_schedule_keeps_the_date(admin_client, blog, draft_data, clock):
    submit(admin_client, add_url(blog), draft_data)
    post = Post.objects.get(slug="new-post")
    draft_date = post.visible_date
    clock.now += timedelta(days=1)
    submit(admin_client, edit_url(post), draft_data, **{"action-publish": "action-publish"})
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == draft_date


def test_later_changes_keep_the_date(admin_client, scheduled_post, draft_data, clock):
    post = scheduled_post
    # This draft is newer than the version that goes live. Wagtail's editor is locked by then, code is not.
    newer = post.get_latest_revision_as_object()
    newer.title = newer.draft_title = "Newer draft"
    newer.save_revision()
    publish_due(clock)
    post.refresh_from_db()
    assert post.title == "new post"
    assert post.visible_date == GO_LIVE

    publish = {"action-publish": "action-publish"}
    submit(admin_client, edit_url(post), draft_data, title="Newer draft", go_live_at=local(GO_LIVE), **publish)
    post.refresh_from_db()
    assert post.title == "Newer draft"
    assert post.visible_date == GO_LIVE

    # Taking the post back and scheduling it again is no first publication.
    post.unpublish()
    again = clock.now + timedelta(days=2)
    submit(admin_client, edit_url(post), draft_data, go_live_at=local(again), **publish)
    clock.now = again + timedelta(minutes=1)
    call_command("publish_scheduled", verbosity=0)
    post.refresh_from_db()
    assert post.live
    assert post.visible_date == GO_LIVE

    submit(admin_client, edit_url(post), draft_data, visible_date=local(CHOSEN), **publish)
    post.refresh_from_db()
    assert post.visible_date == CHOSEN.replace(second=0)


def test_reverting_a_chosen_date_after_the_publication(scheduled_post, clock):
    publish_due(clock)
    automatic = scheduled_post.revisions.earliest("pk")
    draft = scheduled_post.get_latest_revision_as_object()
    draft.visible_date = CHOSEN
    draft.save_revision().publish()
    # The published date was chosen, so an older version brings its own date back.
    automatic.publish()
    scheduled_post.refresh_from_db()
    assert scheduled_post.visible_date == automatic.as_object().visible_date != CHOSEN


def test_form_opened_before_the_publication_keeps_the_date(admin_client, scheduled_post, draft_data, clock):
    opened = rendered_dates(admin_client.get(edit_url(scheduled_post)))
    publish_due(clock)
    data = {**draft_data, **opened, "go_live_at": local(GO_LIVE), "action-publish": "action-publish"}
    assert admin_client.post(edit_url(scheduled_post), data).status_code == 302
    scheduled_post.refresh_from_db()
    assert scheduled_post.visible_date == GO_LIVE


def test_rejected_form_still_knows_the_suggested_date(admin_client, blog, draft_data, clock):
    opened = rendered_dates(admin_client.get(add_url(blog)))
    assert opened == {"visible_date": local(CREATED), "initial-visible_date": local(CREATED)}
    changed = {**opened, "visible_date": local(CHOSEN)}
    response = admin_client.post(add_url(blog), {**draft_data, **changed, "title": ""})
    assert response.status_code == 200
    assert rendered_dates(response) == changed
    # A client that does not send the suggestion gets no made-up one.
    response = admin_client.post(add_url(blog), {**draft_data, "visible_date": local(CHOSEN), "title": ""})
    assert rendered_dates(response) == {"visible_date": local(CHOSEN)}


def test_panel_without_a_form_field(post):
    panel = VisibleDatePanel("visible_date", read_only=True).bind_to_model(Post)
    form_class = panel.get_form_class()
    bound = panel.get_bound_panel(instance=post, form=form_class(instance=post))
    assert "initial-visible_date" not in bound.render_html()
