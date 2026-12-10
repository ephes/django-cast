"""``X-Robots-Tag`` on every HTML page of a ``noindex`` blog, whatever the theme.

The robots meta tag only exists where a template writes it: cast-vue writes none,
and sites override single templates such as ``transcript.html``. The header comes
from the views, so these tests also use a ``vue`` stand-in theme whose templates
have no robots meta tag at all.
"""

import pytest
from django.http import HttpResponse
from django.urls import reverse

from cast.devdata import create_transcript
from cast.robots import BLOG_NOINDEX_ROBOTS, apply_blog_robots_header

THEMES = ["plain", "bootstrap4", "vue"]
VUE_TEMPLATES = [
    "blog_list_of_posts.html",
    "post.html",
    "episode.html",
    "transcript.html",
    "feed_detail.html",
]


@pytest.fixture
def vue_stand_in_theme(settings, tmp_path):
    """A ``vue`` theme like cast-vue: a page shell without a robots meta tag."""
    theme_dir = tmp_path / "cast" / "vue"
    theme_dir.mkdir(parents=True)
    for name in VUE_TEMPLATES:
        (theme_dir / name).write_text("<!DOCTYPE html><html><head><title>Vue</title></head><body>vue</body></html>")
    templates = [dict(engine) for engine in settings.TEMPLATES]
    templates[0]["DIRS"] = [*templates[0]["DIRS"], str(tmp_path)]
    settings.TEMPLATES = templates
    settings.CAST_CUSTOM_THEMES = [("vue", "Vue")]


@pytest.fixture(params=["default", "django"])
def repository(request, settings):
    settings.CAST_REPOSITORY = request.param
    return request.param


@pytest.fixture
def episode_with_transcript(episode):
    create_transcript(
        audio=episode.podcast_audio,
        podlove={"transcripts": [{"start": "00:00:00.620", "speaker": "Host", "text": "Episode segment."}]},
    )
    return episode


def blog_html_urls(post, episode) -> dict[str, str]:
    """Every HTML page of the blog of ``post`` and of the podcast of ``episode``.

    ``post`` and ``episode`` share one audio, so the post transcript route shows the
    episode's transcript under the post's blog.
    """
    blog, podcast = post.blog, episode.blog
    transcript = episode.podcast_audio.transcript
    return {
        "blog index": blog.get_url(),
        "post": post.get_url(),
        "podcast index": podcast.get_url(),
        "episode": episode.get_url(),
        "episode transcript": episode.get_transcript_url(),
        "post transcript": reverse(
            "cast:html-transcript", kwargs={"transcript_pk": transcript.pk, "post_pk": post.pk}
        ),
        "transcript without post": reverse("cast:html-transcript-no-post", kwargs={"transcript_pk": transcript.pk}),
        "blog feed detail": reverse("cast:feed_detail", kwargs={"slug": blog.slug}),
        "podcast feed detail": reverse("cast:feed_detail", kwargs={"slug": podcast.slug}),
        "twitter player": reverse(
            "cast:twitter-player", kwargs={"blog_slug": podcast.slug, "episode_slug": episode.slug}
        ),
    }


def set_noindex(page, value: bool) -> None:
    page.noindex = value
    page.save()


@pytest.mark.django_db
@pytest.mark.parametrize("theme", THEMES)
def test_html_pages_of_noindex_blog_carry_header_in_every_theme(
    client, vue_stand_in_theme, repository, theme, post_with_audio, episode_with_transcript
):
    set_noindex(post_with_audio.blog, True)
    set_noindex(episode_with_transcript.blog, True)

    for name, url in blog_html_urls(post_with_audio, episode_with_transcript).items():
        response = client.get(url, {"theme": theme})
        assert response.status_code == 200, name
        assert response["Content-Type"].startswith("text/html"), name
        assert response.get("X-Robots-Tag") == BLOG_NOINDEX_ROBOTS, name


@pytest.mark.django_db
@pytest.mark.parametrize("theme", THEMES)
def test_html_pages_of_indexable_blog_have_no_header(
    client, vue_stand_in_theme, repository, theme, post_with_audio, episode_with_transcript
):
    for name, url in blog_html_urls(post_with_audio, episode_with_transcript).items():
        response = client.get(url, {"theme": theme})
        assert response.status_code == 200, name
        assert "X-Robots-Tag" not in response, name


@pytest.mark.django_db
def test_noindex_of_one_blog_leaves_other_blogs_alone(client, post_with_audio, episode_with_transcript):
    set_noindex(post_with_audio.blog, True)
    podcast = episode_with_transcript.blog

    for url in [
        podcast.get_url(),
        episode_with_transcript.get_url(),
        episode_with_transcript.get_transcript_url(),
        reverse("cast:feed_detail", kwargs={"slug": podcast.slug}),
    ]:
        assert "X-Robots-Tag" not in client.get(url)
    assert client.get(post_with_audio.get_url())["X-Robots-Tag"] == BLOG_NOINDEX_ROBOTS


@pytest.mark.django_db
def test_transcript_follows_the_blog_of_its_route(client, post_with_audio, episode_with_transcript):
    """Post and episode share one audio: each transcript route answers for its own blog."""
    set_noindex(post_with_audio.blog, True)
    transcript = episode_with_transcript.podcast_audio.transcript

    via_post = client.get(
        reverse("cast:html-transcript", kwargs={"transcript_pk": transcript.pk, "post_pk": post_with_audio.pk})
    )
    via_episode = client.get(episode_with_transcript.get_transcript_url())
    without_post = client.get(reverse("cast:html-transcript-no-post", kwargs={"transcript_pk": transcript.pk}))

    assert via_post["X-Robots-Tag"] == BLOG_NOINDEX_ROBOTS
    assert "X-Robots-Tag" not in via_episode
    assert without_post.context["blog"] is not None
    assert without_post.get("X-Robots-Tag") == (BLOG_NOINDEX_ROBOTS if without_post.context["blog"].noindex else None)


@pytest.mark.django_db
def test_feeds_of_noindex_blog_have_no_header(client, post, episode):
    set_noindex(post.blog, True)
    set_noindex(episode.blog, True)
    urls = [
        reverse("cast:latest_entries_feed", kwargs={"slug": post.blog.slug}),
        reverse("cast:latest_entries_atom_feed", kwargs={"slug": post.blog.slug}),
        reverse("cast:podcast_feed_rss", kwargs={"slug": episode.blog.slug, "audio_format": "m4a"}),
        reverse("cast:podcast_feed_atom", kwargs={"slug": episode.blog.slug, "audio_format": "m4a"}),
    ]

    for url in urls:
        response = client.get(url)
        assert response.status_code == 200, url
        assert "X-Robots-Tag" not in response, url


@pytest.mark.django_db
def test_htmx_paging_fragment_of_noindex_blog_carries_header(client, post):
    set_noindex(post.blog, True)

    response = client.get(post.blog.get_url(), headers={"HX-Request": "true", "HX-Target": "paging-area"})

    assert response.status_code == 200
    assert response["X-Robots-Tag"] == BLOG_NOINDEX_ROBOTS


@pytest.mark.django_db
def test_cached_responses_keep_the_header(client, settings, post):
    # Django never caches a response that sets a cookie, such as the CSRF cookie.
    middleware = [name for name in settings.MIDDLEWARE if name != "django.middleware.csrf.CsrfViewMiddleware"]
    settings.MIDDLEWARE = [
        "django.middleware.cache.UpdateCacheMiddleware",
        *middleware,
        "django.middleware.cache.FetchFromCacheMiddleware",
    ]
    settings.CACHE_MIDDLEWARE_SECONDS = 60
    settings.CACHE_MIDDLEWARE_KEY_PREFIX = "blog-robots-header-test"
    set_noindex(post.blog, True)

    for url in [post.blog.get_url(), post.get_url()]:
        rendered = client.get(url)
        cached = client.get(url)

        assert rendered.templates, url
        assert not cached.templates, f"{url} is served from the cache"
        assert cached["X-Robots-Tag"] == BLOG_NOINDEX_ROBOTS, url


@pytest.mark.parametrize("blog", [None, object()])
def test_apply_blog_robots_header_without_noindex_blog(blog):
    response = apply_blog_robots_header(HttpResponse(), blog)

    assert "X-Robots-Tag" not in response
