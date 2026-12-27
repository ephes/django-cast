from datetime import time

import pytest
from django.urls import reverse
from wagtail.models import PageViewRestriction

from cast.models import ChapterMark
from cast.views import chapters


@pytest.mark.django_db
class TestPodcastChaptersJsonView:
    def _url(self, audio, *, episode_id=None):
        url = reverse("cast:chapters-json", kwargs={"pk": audio.pk})
        if episode_id is not None:
            url = f"{url}?episode_id={episode_id}"
        return url

    @pytest.mark.parametrize("method", ["post", "options", "query"])
    def test_unsupported_methods_are_rejected_before_hydration(self, client, episode, mocker, method):
        lookup = mocker.spy(chapters, "get_object_or_404")
        hydrate = mocker.spy(chapters, "iter_valid_chapters")

        response = client.generic(method.upper(), self._url(episode.podcast_audio, episode_id=episode.pk))

        assert response.status_code == 405
        assert response["Allow"] == "GET, HEAD"
        lookup.assert_not_called()
        hydrate.assert_not_called()

    def test_authorized_episode_anchor_serves_chapters_json(self, client, episode):
        ChapterMark.objects.create(audio=episode.podcast_audio, start=time(0, 2, 0, 123456), title="Middle")
        ChapterMark.objects.create(audio=episode.podcast_audio, start=time(0, 1, 0), title="Intro")

        response = client.get(self._url(episode.podcast_audio, episode_id=episode.pk))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json+chapters"
        assert response.json() == {
            "version": "1.2.0",
            "chapters": [
                {"startTime": 60, "title": "Intro"},
                {"startTime": 120.123456, "title": "Middle"},
            ],
        }

    def test_optional_urls_belong_to_each_valid_chapter(self, client, episode):
        audio = episode.podcast_audio
        for second, title, link, image in [
            (1, "Repeat", "http://example.org/first", "https://example.org/first.png"),
            (2, " ", "https://example.org/skipped", None),
            (3, "Repeat", "https://example.org/second", "https://example.org/second.png"),
            (4, "Image", "ftp://example.org/file", "https://example.org/cover.png"),
            (5, "Link", "https://example.org/page", "https://"),
            (6, "Plain", "", None),
            (7, "Port", "https://example.org:65535", "https://example.org:65536/image.png"),
        ]:
            ChapterMark.objects.create(audio=audio, start=time(second=second), title=title, link=link, image=image)

        response = client.get(self._url(audio))

        assert response.json()["chapters"] == [
            {
                "startTime": 1,
                "title": "Repeat",
                "url": "http://example.org/first",
                "img": "https://example.org/first.png",
            },
            {
                "startTime": 3,
                "title": "Repeat",
                "url": "https://example.org/second",
                "img": "https://example.org/second.png",
            },
            {"startTime": 4, "title": "Image", "img": "https://example.org/cover.png"},
            {"startTime": 5, "title": "Link", "url": "https://example.org/page"},
            {"startTime": 6, "title": "Plain"},
            {"startTime": 7, "title": "Port", "url": "https://example.org:65535"},
        ]

    @pytest.mark.parametrize("method", ["get", "head"])
    def test_login_restricted_episode_requires_login_and_prevents_caching(self, client, episode, admin_user, method):
        ChapterMark.objects.create(
            audio=episode.podcast_audio, start=time(0, 1), title="Intro", link="https://example.org/private"
        )
        PageViewRestriction.objects.create(page=episode, restriction_type=PageViewRestriction.LOGIN)
        url = self._url(episode.podcast_audio, episode_id=episode.pk)

        request = getattr(client, method)
        assert request(url).status_code == 404
        client.force_login(admin_user)
        response = request(url)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json+chapters"
        assert response["Cache-Control"] == "private, no-store"
        assert {"Cookie", "Authorization"} <= set(response["Vary"].split(", "))
        if method == "head":
            assert response.content == b""
        else:
            assert response.json()["chapters"] == [
                {"startTime": 60, "title": "Intro", "url": "https://example.org/private"}
            ]

    @pytest.mark.parametrize("method", ["get", "head"])
    def test_missing_episode_id_serves_public_chapters_json(self, client, episode, method):
        ChapterMark.objects.create(audio=episode.podcast_audio, start=time(0, 1, 0), title="Intro")

        response = getattr(client, method)(self._url(episode.podcast_audio))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json+chapters"
        assert not response.has_header("Cache-Control")
        if method == "head":
            assert response.content == b""
        else:
            assert response.json() == {"version": "1.2.0", "chapters": [{"startTime": 60, "title": "Intro"}]}

    def test_mismatched_episode_id_returns_404(self, client, episode, post):
        ChapterMark.objects.create(audio=episode.podcast_audio, start=time(0, 1, 0), title="Intro")

        response = client.get(self._url(episode.podcast_audio, episode_id=post.pk))

        assert response.status_code == 404

    def test_empty_episode_id_returns_404(self, client, episode):
        ChapterMark.objects.create(audio=episode.podcast_audio, start=time(0, 1, 0), title="Intro")

        response = client.get(self._url(episode.podcast_audio, episode_id=""))

        assert response.status_code == 404

    def test_authorized_episode_anchor_serves_empty_chapters_json(self, client, episode):
        response = client.get(self._url(episode.podcast_audio, episode_id=episode.pk))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json+chapters"
        assert response.json() == {"version": "1.2.0", "chapters": []}
