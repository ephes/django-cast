from django.test import override_settings
from django.urls import reverse
from wagtail.models import Site

from cast import appsettings
from cast.models import Audio
from cast.views.feed import get_podcast_feed_urls
from tests.factories import BlogFactory, EpisodeFactory, PodcastFactory, PostFactory
from tests.multisite_helpers import create_site_root


class TestFeedDetailForBlog:
    def test_feed_detail_returns_200(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_feed_detail_contains_blog_rss_url(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url)
        content = response.content.decode()
        rss_url = reverse("cast:latest_entries_feed", kwargs={"slug": blog.slug})
        assert rss_url in content

    def test_feed_detail_contains_blog_atom_url(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url)
        content = response.content.decode()
        atom_url = reverse("cast:latest_entries_atom_feed", kwargs={"slug": blog.slug})
        assert atom_url in content

    def test_feed_detail_blog_has_no_podcast_content(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url)
        content = response.content.decode()
        assert "Podcast Feeds" not in content


class TestFeedDetailForPodcast:
    def test_feed_detail_returns_200(self, client, podcast):
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_feed_detail_contains_all_format_feed_urls(self, client, podcast, audio, body):
        for audio_format in Audio.audio_formats:
            setattr(audio, audio_format, f"cast_audio/episode.{audio_format}")
        audio.save()
        EpisodeFactory(owner=podcast.owner, parent=podcast, title="e", slug="e", podcast_audio=audio, body=body)
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        for audio_format in Audio.audio_formats:
            rss_url = reverse("cast:podcast_feed_rss", kwargs={"slug": podcast.slug, "audio_format": audio_format})
            atom_url = reverse("cast:podcast_feed_atom", kwargs={"slug": podcast.slug, "audio_format": audio_format})
            assert rss_url in content
            assert atom_url in content

    def test_feed_detail_with_apple_podcasts(self, client, podcast, monkeypatch):
        apple_url = "https://podcasts.apple.com/podcast/test"
        monkeypatch.setattr(
            appsettings,
            "CAST_FOLLOW_LINKS",
            {"apple_podcasts": apple_url},
        )
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert apple_url in content

    def test_feed_detail_without_apple_podcasts(self, client, podcast, monkeypatch):
        monkeypatch.setattr(appsettings, "CAST_FOLLOW_LINKS", {})
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert "Apple Podcasts" not in content

    def test_feed_detail_with_spotify(self, client, podcast, monkeypatch):
        spotify_url = "https://open.spotify.com/show/test"
        monkeypatch.setattr(
            appsettings,
            "CAST_FOLLOW_LINKS",
            {"spotify": spotify_url},
        )
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert spotify_url in content

    def test_feed_detail_without_spotify(self, client, podcast, monkeypatch):
        monkeypatch.setattr(appsettings, "CAST_FOLLOW_LINKS", {})
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert "Spotify" not in content

    def test_feed_detail_with_youtube(self, client, podcast, monkeypatch):
        youtube_url = "https://www.youtube.com/@test"
        monkeypatch.setattr(
            appsettings,
            "CAST_FOLLOW_LINKS",
            {"youtube": youtube_url},
        )
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert youtube_url in content

    def test_feed_detail_without_youtube(self, client, podcast, monkeypatch):
        monkeypatch.setattr(appsettings, "CAST_FOLLOW_LINKS", {})
        url = reverse("cast:feed_detail", kwargs={"slug": podcast.slug})
        response = client.get(url)
        content = response.content.decode()
        assert "YouTube" not in content


class TestFeedDetail404:
    def test_nonexistent_slug_returns_404(self, client, site):
        url = reverse("cast:feed_detail", kwargs={"slug": "nonexistent"})
        response = client.get(url)
        assert response.status_code == 404

    def test_feed_slug_requires_a_matching_or_default_wagtail_site(self, client, blog, site, settings):
        hostname = "feed-host.example"
        settings.ALLOWED_HOSTS = [hostname]
        url = reverse("cast:latest_entries_feed", kwargs={"slug": blog.slug})

        assert client.get(url, HTTP_HOST=hostname).status_code == 200

        site.is_default_site = False
        site.save(update_fields=["is_default_site"])
        assert client.get(url, HTTP_HOST=hostname).status_code == 404

        Site.objects.create(hostname=hostname, root_page=site.root_page)
        assert client.get(url, HTTP_HOST=hostname).status_code == 200


class TestFeedDetailRoutingNonConflict:
    """Verify feed detail page and XML feed routes don't shadow each other."""

    def test_feed_xml_still_reachable(self, client, blog):
        rss_url = reverse("cast:latest_entries_feed", kwargs={"slug": blog.slug})
        response = client.get(rss_url)
        assert response.status_code == 200
        assert "xml" in response["Content-Type"]

    def test_feed_detail_returns_html(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url)
        assert response.status_code == 200
        assert "text/html" in response["Content-Type"]

    def test_feed_detail_uses_current_site_for_duplicate_blog_slug(self, client, user):
        site1, site1_root = create_site_root(
            owner=user, hostname="feed-site1.local", slug="feed-site1-root", title="Feed Site 1"
        )
        _site2, site2_root = create_site_root(
            owner=user, hostname="feed-site2.local", slug="feed-site2-root", title="Feed Site 2"
        )
        blog1 = BlogFactory(owner=user, title="Site 1 Blog", slug="shared-feed", parent=site1_root)
        BlogFactory(owner=user, title="Site 2 Blog", slug="shared-feed", parent=site2_root)

        url = reverse("cast:feed_detail", kwargs={"slug": blog1.slug})
        with override_settings(ALLOWED_HOSTS=["testserver", site1.hostname, "feed-site2.local"]):
            response = client.get(url, HTTP_HOST=site1.hostname)

        assert response.status_code == 200
        content = response.content.decode()
        assert "Site 1 Blog" in content
        assert "Site 2 Blog" not in content

    def test_site_root_blog_resolves_feed_and_episode(self, client, user, audio, settings):
        site1, site1_root = create_site_root(
            owner=user, hostname="blog-root.example", slug="first-root", title="First Site"
        )
        _site2, site2_root = create_site_root(
            owner=user, hostname="adjacent.example", slug="second-root", title="Second Site"
        )
        blog1 = BlogFactory(owner=user, title="Root Blog", slug="shared-blog", parent=site1_root)
        blog2 = BlogFactory(owner=user, title="Adjacent Blog", slug=blog1.slug, parent=site2_root)
        episode1 = EpisodeFactory(
            owner=user, title="Local Episode", slug="shared-episode", parent=blog1, podcast_audio=audio
        )
        episode2 = EpisodeFactory(
            owner=user, title="Adjacent Episode", slug=episode1.slug, parent=blog2, podcast_audio=audio
        )
        site1.root_page = blog1
        site1.save(update_fields=["root_page"])
        settings.ALLOWED_HOSTS = [site1.hostname]

        response = client.get(reverse("cast:feed_detail", args=[blog1.slug]), HTTP_HOST=site1.hostname)
        assert response.status_code == 200
        assert b"Root Blog" in response.content
        assert b"Adjacent Blog" not in response.content

        response = client.get(
            reverse("cast:twitter-player", args=[blog1.slug, episode1.slug]), HTTP_HOST=site1.hostname
        )
        assert response.status_code == 200
        assert str(episode1.uuid).encode() in response.content
        assert str(episode2.uuid).encode() not in response.content

    def test_feed_xml_uses_current_site_for_duplicate_blog_slug(self, client, user, body):
        site1, site1_root = create_site_root(
            owner=user, hostname="feed-xml1.local", slug="feed-xml1-root", title="Feed XML 1"
        )
        _site2, site2_root = create_site_root(
            owner=user, hostname="feed-xml2.local", slug="feed-xml2-root", title="Feed XML 2"
        )
        blog1 = BlogFactory(owner=user, title="Site 1 Blog", slug="shared-feed-xml", parent=site1_root)
        blog2 = BlogFactory(owner=user, title="Site 2 Blog", slug="shared-feed-xml", parent=site2_root)
        PostFactory(owner=user, title="Site 1 Post", slug="site-1-post", body=body, parent=blog1)
        PostFactory(owner=user, title="Site 2 Post", slug="site-2-post", body=body, parent=blog2)

        url = reverse("cast:latest_entries_feed", kwargs={"slug": blog1.slug})
        with override_settings(ALLOWED_HOSTS=["testserver", site1.hostname, "feed-xml2.local"]):
            response = client.get(url, HTTP_HOST=site1.hostname)

        assert response.status_code == 200
        content = response.content.decode()
        assert "Site 1 Post" in content
        assert "Site 2 Post" not in content
        assert f"http://{site1.hostname}{url}" in content

    def test_podcast_feed_uses_current_site_for_duplicate_podcast_slug(self, client, user, audio, body):
        site1, site1_root = create_site_root(
            owner=user, hostname="podcast-feed1.local", slug="podcast-feed1-root", title="Podcast Feed 1"
        )
        _site2, site2_root = create_site_root(
            owner=user, hostname="podcast-feed2.local", slug="podcast-feed2-root", title="Podcast Feed 2"
        )
        podcast1 = PodcastFactory(owner=user, title="Podcast 1", slug="shared-podcast-feed", parent=site1_root)
        podcast2 = PodcastFactory(owner=user, title="Podcast 2", slug="shared-podcast-feed", parent=site2_root)
        EpisodeFactory(
            owner=user, title="Episode 1", slug="episode-1", body=body, parent=podcast1, podcast_audio=audio
        )
        EpisodeFactory(
            owner=user, title="Episode 2", slug="episode-2", body=body, parent=podcast2, podcast_audio=audio
        )

        url = reverse("cast:podcast_feed_rss", kwargs={"slug": podcast1.slug, "audio_format": "m4a"})
        with override_settings(ALLOWED_HOSTS=["testserver", site1.hostname, "podcast-feed2.local"]):
            response = client.get(url, HTTP_HOST=site1.hostname)

        assert response.status_code == 200
        content = response.content.decode()
        assert "Episode 1" in content
        assert "Episode 2" not in content
        assert f"http://{site1.hostname}{url}" in content


class TestFeedDetailTemplateSelection:
    def test_uses_plain_template_via_query_param(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url, {"template_base_dir": "plain"})
        assert response.status_code == 200
        assert "cast/plain/feed_detail.html" in [t.name for t in response.templates]

    def test_uses_bootstrap4_template_via_query_param(self, client, blog):
        url = reverse("cast:feed_detail", kwargs={"slug": blog.slug})
        response = client.get(url, {"template_base_dir": "bootstrap4"})
        assert response.status_code == 200
        assert "cast/bootstrap4/feed_detail.html" in [t.name for t in response.templates]


class TestFeedDetailTemplateFallback:
    def test_theme_without_the_optional_template_uses_plain(self, client, blog, mocker):
        mocker.patch("cast.views.feed.get_template_base_dir", return_value="theme-without-feed-detail")

        response = client.get(reverse("cast:feed_detail", kwargs={"slug": blog.slug}))

        assert response.status_code == 200
        assert "cast/plain/feed_detail.html" in [t.name for t in response.templates]


class TestGetPodcastFeedUrls:
    def test_lists_only_feeds_with_episodes_and_the_most_complete_one_first(self, podcast, user, body):
        assert get_podcast_feed_urls(podcast) == []
        for number, formats in enumerate((["mp3"], ["mp3", "m4a"], ["opus"])):
            files = {audio_format: f"cast_audio/{number}.{audio_format}" for audio_format in formats}
            audio = Audio.objects.create(user=user, title=str(number), **files)
            slug = f"episode-{number}"
            live = "opus" not in formats
            EpisodeFactory(
                owner=user, parent=podcast, title=slug, slug=slug, podcast_audio=audio, body=body, live=live
            )

        feeds = get_podcast_feed_urls(podcast)

        assert [feed["format"] for feed in feeds] == ["mp3", "m4a"]
        for feed in feeds:
            assert "format" in feed
            assert "format_label" in feed
            assert "rss_url" in feed
            assert "atom_url" in feed
            assert feed["format"] in Audio.audio_formats
            assert feed["format_label"] == feed["format"].upper()
            assert "rss.xml" in feed["rss_url"]
            assert "atom.xml" in feed["atom_url"]
