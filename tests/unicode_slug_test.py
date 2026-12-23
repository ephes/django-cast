"""Wagtail allows Unicode in page slugs, so every route and API that carries one has to as well."""

from urllib.parse import quote
from xml.etree import ElementTree

import pytest
from django.urls import Resolver404, resolve, reverse

from cast import appsettings
from cast.devdata import create_transcript
from cast.models import Blog, Post
from cast.site_lookup import public_feed_alternates

ATOM = "{http://www.w3.org/2005/Atom}"
PODCAST_SLUG = "küchen-funk"
EPISODE_SLUG = "über-brötchen"
FEED_ROUTES = [
    ("latest_entries_feed", {}),
    ("latest_entries_atom_feed", {}),
    ("podcast_feed_rss", {"audio_format": "m4a"}),
    ("podcast_feed_atom", {"audio_format": "m4a"}),
]

pytestmark = pytest.mark.django_db


def rename(page, slug):
    page.slug = slug
    page.save()
    return page


@pytest.fixture(params=["episode", "podcast", "both"])
def unicode_episode(request, episode):
    """An episode with a transcript where the episode, its podcast or both have an umlaut in the slug."""
    segment = {"start": "00:00:00.620", "end": "00:00:05.160", "speaker": "Host", "text": "Hallo und willkommen."}
    create_transcript(audio=episode.podcast_audio, podlove={"transcripts": [segment]})
    if request.param != "episode":
        rename(episode.podcast, PODCAST_SLUG)
    if request.param != "podcast":
        rename(episode, EPISODE_SLUG)
    return type(episode).objects.get(pk=episode.pk)


@pytest.fixture(params=["default", "django"])
def repository(request, monkeypatch, use_dummy_cache_backend):
    monkeypatch.setattr(appsettings, "CAST_REPOSITORY", request.param)


@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
def test_pages_with_unicode_slugs_render(client, unicode_episode, repository, theme):
    podcast = unicode_episode.podcast
    Blog.objects.filter(pk=podcast.pk).update(template_base_dir=theme)

    detail = client.get(unicode_episode.get_url())
    assert detail.status_code == 200
    slugs = {"blog_slug": podcast.slug, "episode_slug": unicode_episode.slug}
    assert reverse("cast:twitter-player", kwargs=slugs) in detail.context["player_url"]
    assert reverse("cast:episode-transcript", kwargs=slugs) in detail.context["episode_transcript_url"]

    index = client.get(podcast.get_url())
    assert index.status_code == 200
    assert unicode_episode.get_url() in index.content.decode()


@pytest.mark.parametrize("route, kwargs", FEED_ROUTES)
def test_feeds_with_unicode_slugs_list_the_episode(client, unicode_episode, repository, route, kwargs):
    podcast = unicode_episode.podcast

    response = client.get(reverse(f"cast:{route}", kwargs={"slug": podcast.slug, **kwargs}))

    assert response.status_code == 200
    root = ElementTree.fromstring(response.content)
    if "atom" in route:
        links = [link.get("href") for link in root.findall(f"{ATOM}entry/{ATOM}link[@rel='alternate']")]
    else:
        links = [link.text for link in root.findall("./channel/item/link")]
    path = "/".join(["", quote(podcast.slug), quote(unicode_episode.slug), ""])
    assert len(links) == 1
    assert links[0].endswith(path)


def test_episode_views_with_unicode_slugs(client, unicode_episode):
    podcast = unicode_episode.podcast
    slugs = {"blog_slug": podcast.slug, "episode_slug": unicode_episode.slug}

    transcript = client.get(unicode_episode.get_transcript_url())
    assert "Hallo und willkommen." in transcript.content.decode()
    assert client.get(reverse("cast:twitter-player", kwargs=slugs)).status_code == 200
    feed_detail = client.get(reverse("cast:feed_detail", kwargs={"slug": podcast.slug}))
    assert feed_detail.status_code == 200
    assert reverse("cast:podcast_feed_rss", args=[podcast.slug, "mp3"]) in feed_detail.content.decode()


def test_page_api_with_unicode_slugs(client, unicode_episode):
    url = reverse("cast:api:wagtail:pages:detail", kwargs={"pk": unicode_episode.pk})

    page = client.get(url, {"fields": "html_overview,html_detail,podlove_players"})
    found = client.get(
        reverse("cast:api:wagtail:pages:listing"), {"type": "cast.Episode", "slug": unicode_episode.slug}
    )

    assert page.status_code == 200
    assert page.json()["meta"]["slug"] == unicode_episode.slug
    assert [item["id"] for item in found.json()["items"]] == [unicode_episode.pk]


def test_blog_with_unicode_slugs(client, rf, post, use_dummy_cache_backend):
    rename(post, "grüße-aus-der-küche")
    blog = rename(post.blog, "küche")
    post = Post.objects.get(pk=post.pk)

    assert client.get(blog.get_url()).status_code == 200
    assert client.get(post.get_url()).status_code == 200
    alternates = public_feed_alternates(rf.get("/"), blog)
    assert [url for _, _, url in alternates["feeds"]] == [
        f"/cast/{quote('küche')}/feed/rss.xml",
        f"/cast/{quote('küche')}/feed/atom.xml",
    ]
    for _, _, url in alternates["feeds"]:
        response = client.get(url)
        assert response.status_code == 200
        assert quote("grüße-aus-der-küche") in response.content.decode()


def test_addresses_with_ascii_slugs_stay_the_same():
    slugs = {"blog_slug": "My_blog", "episode_slug": "ep-1"}
    assert reverse("cast:episode-transcript", kwargs=slugs) == "/cast/My_blog/ep-1/transcript/"
    assert reverse("cast:twitter-player", kwargs=slugs) == "/cast/My_blog/ep-1/twitter-player/"
    assert reverse("cast:feed_detail", args=["My_blog"]) == "/cast/My_blog/feed/"
    assert reverse("cast:latest_entries_feed", args=["My_blog"]) == "/cast/My_blog/feed/rss.xml"
    assert reverse("cast:latest_entries_atom_feed", args=["My_blog"]) == "/cast/My_blog/feed/atom.xml"
    assert reverse("cast:podcast_feed_rss", args=["My_blog", "mp3"]) == "/cast/My_blog/feed/podcast/mp3/rss.xml"
    assert reverse("cast:podcast_feed_atom", args=["My_blog", "mp3"]) == "/cast/My_blog/feed/podcast/mp3/atom.xml"
    assert reverse("cast:newsletter-subscribe", args=["My_blog"]) == "/cast/newsletter/subscribe/My_blog/"
    assert resolve("/cast/My_blog/ep-1/transcript/").kwargs == slugs


@pytest.mark.parametrize("slug", ["\x00", "a.b", "a b"])
@pytest.mark.parametrize("path", ["{0}/feed/rss.xml", "{0}/{0}/transcript/", "newsletter/subscribe/{0}/"])
def test_text_that_is_no_slug_matches_no_route(slug, path):
    """PostgreSQL would answer a NUL character in a query parameter with an error."""
    assert resolve("/" + path.format("käse"), urlconf="cast.urls")
    with pytest.raises(Resolver404):
        resolve("/" + path.format(slug), urlconf="cast.urls")


def editor_posts(client, parent, slug):
    return client.get(reverse("cast:api:editor_post_create"), {"parent": parent.pk, "slug": slug})


def test_editor_api_accepts_the_unicode_slugs_of_pages(admin_client, blog, settings):
    data = {"parent": {"id": blog.pk}, "title": "Käse", "slug": "käse", "overview": []}
    created = admin_client.post(reverse("cast:api:editor_post_create"), data, content_type="application/json")
    assert (created.status_code, created.json()["slug"]) == (201, "käse")
    detail_url = created.json()["api_url"]

    found = editor_posts(admin_client, blog, "käse")
    assert (found.status_code, found.json()["id"]) == (200, created.json()["id"])

    changes = {"slug": "brötchen", "base_revision_id": created.json()["latest_revision_id"]}
    changed = admin_client.patch(detail_url, changes, content_type="application/json")
    assert (changed.status_code, changed.json()["slug"]) == (200, "brötchen")

    duplicate = admin_client.post(
        reverse("cast:api:editor_post_create"), {**data, "slug": "brötchen"}, content_type="application/json"
    )
    assert duplicate.json()["errors"]["slug"][0]["code"] == "duplicate"

    # Like Wagtail's page form, new slugs follow the setting; existing pages can still be found.
    settings.WAGTAIL_ALLOW_UNICODE_SLUGS = False
    refused = admin_client.post(
        reverse("cast:api:editor_post_create"), {**data, "slug": "öl"}, content_type="application/json"
    )
    assert (refused.status_code, list(refused.json()["errors"])) == (400, ["slug"])
    assert editor_posts(admin_client, blog, "brötchen").status_code == 200
