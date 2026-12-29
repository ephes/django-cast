"""Rendered content of the built-in ``plain`` theme.

The plain theme is selectable by visitors, it is the fallback for transcript and
feed pages of themes without those templates, and it renders the error pages when
the database is down. These tests check what a visitor gets to see, not only which
template was picked.
"""

import re

import pytest
from django.template import Context, Engine
from django.template.backends.django import get_installed_libraries
from django.template.loader import get_template
from django.urls import reverse
from django.utils import translation

from cast.devdata import create_transcript
from cast.models import TemplateBaseDirectory
from cast.views import defaults

PLACEHOLDERS = (
    "The header",
    "The footer",
    "Use this document",
    "Title of my Site!",
    "Description of my site",
    'lang="en-US"',
)


def split_head_and_main(content: str) -> tuple[str, str]:
    head, body = content.split("</head>", 1)
    main = re.search(r"<main[^>]*>(.*)</main>", body, re.DOTALL)
    assert main is not None, "plain pages render their content inside <main>"
    return head, main.group(1)


def assert_plain_page(content: str, *, title: str, main_text: str, robots: str) -> None:
    for placeholder in PLACEHOLDERS:
        assert placeholder not in content
    head, main = split_head_and_main(content)
    assert content.count("<title") == 1
    assert head.count("<title") == 1
    head_title = re.search(r"<title>(.*?)</title>", head, re.DOTALL)
    assert head_title is not None
    assert head_title.group(1).strip() == title
    assert main_text in main
    assert f'<meta name="robots" content="{robots}">' in head
    assert re.search(r'<html lang="[a-z]{2}(-[a-z0-9]+)?">', content)


@pytest.fixture
def episode_with_transcript(episode):
    create_transcript(
        audio=episode.podcast_audio,
        podlove={"transcripts": [{"start": "00:00:00.620", "speaker": "Host", "text": "Plain transcript segment."}]},
    )
    return episode


def transcript_url(episode) -> str:
    return reverse("cast:episode-transcript", kwargs={"blog_slug": episode.blog.slug, "episode_slug": episode.slug})


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
@pytest.mark.parametrize("seo_title", ["", "Title for search engines"])
def test_blog_index_has_a_title(client, blog, theme, seo_title):
    blog.seo_title = seo_title
    blog.search_description = ""
    blog.save()

    content = client.get(blog.get_url(), {"theme": theme}).content.decode()

    assert re.findall(r"<title>\s*(.*?)\s*</title>", content) == [seo_title or blog.title]
    assert f'<meta name="description" content="{blog.title}">' in content


@pytest.mark.django_db
class TestPlainThemePages:
    def test_post(self, client, post):
        response = client.get(post.get_url(), {"theme": "plain"})

        assert response.status_code == 200
        content = response.content.decode()
        assert_plain_page(content, title=post.title, main_text=post.title, robots="index, follow")
        head, _main = split_head_and_main(content)
        assert head.count('name="description"') == 1
        assert f'<meta name="description" content="{post.title}">' in head
        page_header = content.split("<body>", 1)[1].split("<main", 1)[0]
        assert f'<a href="{post.blog.url}">{post.blog.title}</a>' in page_header

    def test_episode(self, client, episode):
        response = client.get(episode.get_url(), {"theme": "plain"})

        assert response.status_code == 200
        assert "cast/plain/episode.html" in [template.name for template in response.templates]
        assert_plain_page(
            response.content.decode(), title=episode.title, main_text=episode.title, robots="index, follow"
        )

    def test_transcript(self, client, episode_with_transcript):
        episode = episode_with_transcript

        response = client.get(transcript_url(episode), {"theme": "plain"})

        assert response.status_code == 200
        content = response.content.decode()
        assert_plain_page(
            content,
            title=f"Transcript: {episode.title}",
            main_text="Plain transcript segment.",
            robots="index, follow",
        )
        assert "Back to episode" in split_head_and_main(content)[1]

    def test_transcript_fallback_for_theme_without_transcript(self, client, episode_with_transcript, mocker):
        episode = episode_with_transcript
        mocker.patch.object(type(episode), "get_template_base_dir", return_value="theme-without-transcript")

        response = client.get(transcript_url(episode))

        assert response.status_code == 200
        assert "cast/plain/transcript.html" in [template.name for template in response.templates]
        assert_plain_page(
            response.content.decode(),
            title=f"Transcript: {episode.title}",
            main_text="Plain transcript segment.",
            robots="index, follow",
        )

    def test_transcript_without_episode(self, client, episode_with_transcript):
        transcript = episode_with_transcript.podcast_audio.transcript

        response = client.get(
            reverse("cast:html-transcript-no-post", kwargs={"transcript_pk": transcript.pk}), {"theme": "plain"}
        )

        assert response.status_code == 200
        assert_plain_page(
            response.content.decode(),
            title="Transcript",
            main_text="Plain transcript segment.",
            robots="index, follow",
        )

    def test_transcript_and_feed_detail_follow_blog_noindex(self, client, episode_with_transcript):
        episode = episode_with_transcript
        podcast = episode.blog
        podcast.noindex = True
        podcast.save()

        transcript = client.get(transcript_url(episode), {"theme": "plain"}).content.decode()
        feed_detail = client.get(
            reverse("cast:feed_detail", kwargs={"slug": podcast.slug}), {"theme": "plain"}
        ).content.decode()

        assert_plain_page(
            transcript,
            title=f"Transcript: {episode.title}",
            main_text="Plain transcript segment.",
            robots="noindex, nofollow",
        )
        assert_plain_page(
            feed_detail, title=f"Subscribe – {podcast.title}", main_text="Podcast Feeds", robots="noindex, nofollow"
        )

    def test_transcript_routes_without_episode_follow_blog_noindex(self, client, blog, post_with_audio, audio):
        transcript = create_transcript(
            audio=audio, podlove={"transcripts": [{"start": "00:00:01.000", "text": "Post transcript segment."}]}
        )
        blog.noindex = True
        blog.save()

        response = client.get(
            reverse("cast:html-transcript", kwargs={"transcript_pk": transcript.pk, "post_pk": post_with_audio.pk}),
            {"theme": "plain"},
        )

        assert response.status_code == 200
        assert_plain_page(
            response.content.decode(),
            title="Transcript",
            main_text="Post transcript segment.",
            robots="noindex, nofollow",
        )

    def test_transcript_without_episode_uses_the_granting_episodes_blog(self, client, episode_with_transcript):
        podcast = episode_with_transcript.blog
        podcast.noindex = True
        podcast.save()
        transcript = episode_with_transcript.podcast_audio.transcript

        response = client.get(
            reverse("cast:html-transcript-no-post", kwargs={"transcript_pk": transcript.pk}), {"theme": "plain"}
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert_plain_page(
            content, title="Transcript", main_text="Plain transcript segment.", robots="noindex, nofollow"
        )
        assert podcast.title in content.split("<body>", 1)[1].split("<main", 1)[0]

    def test_feed_detail_fallback_for_theme_without_feed_detail(self, client, podcast, mocker):
        mocker.patch("cast.views.feed.get_template_base_dir", return_value="theme-without-feed-detail")

        response = client.get(reverse("cast:feed_detail", kwargs={"slug": podcast.slug}))

        assert response.status_code == 200
        assert "cast/plain/feed_detail.html" in [template.name for template in response.templates]
        assert_plain_page(
            response.content.decode(),
            title=f"Subscribe – {podcast.title}",
            main_text="<h2>Feeds</h2>",
            robots="index, follow",
        )
        # No episode, no podcast feed to list.
        assert "Podcast Feeds" not in response.content.decode()

    def test_language_follows_the_active_language(self, client, post):
        with translation.override("de"):
            content = client.get(post.get_url(), {"theme": "plain"}).content.decode()

        assert '<html lang="de">' in content


@pytest.fixture
def plain_site_theme(site):
    """Error pages use the site theme (and plain when the database is down), not ``?theme=``."""
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})


ERROR_PAGES = [
    pytest.param(defaults.bad_request, 400, "Bad Request", "Something in your request was just not right.", id="400"),
    pytest.param(defaults.permission_denied, 403, "Permission Denied", "Authorization failed.", id="403"),
    pytest.param(defaults.csrf_failure, 403, "Forbidden (403)", "CSRF verification failed.", id="403_csrf"),
    pytest.param(
        defaults.page_not_found, 404, "Page not found", "This is not the page you were looking for.", id="404"
    ),
    pytest.param(defaults.server_error, 500, "Server Error", "Looks like something went wrong!", id="500"),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("view", "status", "title", "message"), ERROR_PAGES)
def test_error_pages(plain_site_theme, rf, view, status, title, message):
    request = rf.get("/missing/", {"theme": "plain"})
    request.session = {}

    response = view(request) if view is defaults.server_error else view(request, Exception())

    assert response.status_code == status
    assert_plain_page(response.content.decode(), title=title, main_text=message, robots="noindex, nofollow")


@pytest.mark.django_db
def test_not_found_through_the_client(plain_site_theme, client):
    response = client.get("/this-page-does-not-exist/", {"theme": "plain"})

    assert response.status_code == 404
    assert_plain_page(
        response.content.decode(),
        title="Page not found",
        main_text="This is not the page you were looking for.",
        robots="noindex, nofollow",
    )


def test_server_error_renders_without_request_context():
    content = get_template("cast/plain/500.html").render()

    assert_plain_page(
        content, title="Server Error", main_text="Looks like something went wrong!", robots="noindex, nofollow"
    )


def test_styleguide_renders_its_sections_inside_main():
    # A stub replaces the styleguide sections, which need the seeded styleguide data.
    engine = Engine(
        loaders=[
            ("django.template.loaders.locmem.Loader", {"cast/styleguide/layout.html": "<p>Styleguide sections</p>"}),
            "django.template.loaders.app_directories.Loader",
        ],
        libraries=get_installed_libraries(),
    )

    content = engine.get_template("cast/plain/styleguide/index.html").render(Context())

    assert_plain_page(content, title="Styleguide", main_text="Styleguide sections", robots="index, follow")


@pytest.mark.django_db
def test_podcast_list_has_no_english_texts_on_a_german_page(client, podcast, settings):
    settings.LANGUAGE_CODE = "de"
    podcast.template_base_dir = "plain"
    podcast.description = "<p>Worum es geht.</p>"
    podcast.email = "podcast@example.org"
    podcast.save()
    with translation.override("de"):
        content = client.get(podcast.get_url()).content.decode()
    assert "<h2>Beschreibung</h2>" in content
    assert '<button type="submit">Übernehmen</button>' in content
    assert '<a href="mailto:podcast@example.org">E-Mail' in content
    assert "Description" not in content
    assert "Submit" not in content
