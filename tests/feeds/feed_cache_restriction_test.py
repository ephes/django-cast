"""Cached feeds must stop listing an entry once a view restriction on it commits.

The built-in feed routes sit behind a five-minute response cache. A committed
``PageViewRestriction`` change rotates the feed cache generation, and each
request reads that generation before rendering. A render that was already in
flight during the change therefore stores its stale response under the old
generation, where no later request looks for it.
"""

from typing import Any

import pytest
from django.core.cache import cache, caches
from django.test import TestCase
from django.urls import reverse
from wagtail.models import PageViewRestriction

from cast import feeds

FEED_ROUTES = {
    "latest_entries_feed": feeds.LatestEntriesFeed,
    "latest_entries_atom_feed": feeds.LatestEntriesAtomFeed,
    "podcast_feed_rss": feeds.RssPodcastFeed,
    "podcast_feed_atom": feeds.AtomPodcastFeed,
}


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(params=sorted(FEED_ROUTES))
def route(request):
    return request.param


@pytest.fixture
def entry(route, post, episode):
    return episode if route.startswith("podcast_") else post


@pytest.fixture
def feed_url(route, entry):
    kwargs = {"slug": entry.blog.slug}
    if route.startswith("podcast_"):
        kwargs["audio_format"] = "m4a"
    return reverse(f"cast:{route}", kwargs=kwargs)


def _create_restriction(page, kind: str) -> PageViewRestriction:
    if kind == "password":
        return PageViewRestriction.objects.create(
            page=page, restriction_type=PageViewRestriction.PASSWORD, password="sesame"
        )
    return PageViewRestriction.objects.create(page=page, restriction_type=PageViewRestriction.LOGIN)


def restrict(page, kind: str = "login") -> PageViewRestriction:
    # Each test runs inside a transaction; run on-commit callbacks as a real
    # commit would.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return _create_restriction(page, kind)


def lists(response, entry) -> bool:
    assert response.status_code == 200
    return entry.title in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["login", "password"])
def test_warm_feed_cache_drops_entry_once_restriction_commits(client, feed_url, entry, kind):
    assert lists(client.get(feed_url), entry)
    assert lists(client.get(feed_url), entry)  # served from the cache

    restrict(entry, kind)

    assert not lists(client.get(feed_url), entry)


@pytest.mark.django_db
def test_feed_render_in_flight_during_restriction_is_not_served_later(client, feed_url, route, entry, monkeypatch):
    feed_class = FEED_ROUTES[route]
    original_call = feed_class.__call__
    restricted: list[PageViewRestriction] = []

    def render_then_restrict(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        # The public feed is rendered, then the restriction commits before the
        # response cache stores that (now stale) response.
        response = original_call(self, request, *args, **kwargs)
        if not restricted:
            restricted.append(restrict(entry))
        return response

    monkeypatch.setattr(feed_class, "__call__", render_then_restrict)

    assert lists(client.get(feed_url), entry)
    assert restricted

    assert not lists(client.get(feed_url), entry)


@pytest.mark.django_db
def test_generation_is_read_before_the_restricted_root_guard_queries(client, feed_url, route, monkeypatch):
    # Under ATOMIC_REQUESTS with snapshot isolation the guard's query fixes the
    # request's snapshot. A rotation committed after that query must not be the
    # generation the (pre-restriction) render is cached under.
    from cast import site_lookup

    original_guard = site_lookup.get_site_specific_unrestricted_page_or_404
    rotated: list[bool] = []

    def guard_then_rotate(*args: Any, **kwargs: Any) -> Any:
        page = original_guard(*args, **kwargs)
        if not rotated:
            rotated.append(True)
            feeds.rotate_feed_cache_generation()
        return page

    monkeypatch.setattr(site_lookup, "get_site_specific_unrestricted_page_or_404", guard_then_rotate)
    feed_class = FEED_ROUTES[route]
    original_call = feed_class.__call__
    renders: list[bool] = []

    def counting_call(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        renders.append(True)
        return original_call(self, request, *args, **kwargs)

    monkeypatch.setattr(feed_class, "__call__", counting_call)

    client.get(feed_url)
    client.get(feed_url)

    # The first response was stored under the pre-rotation generation, so the
    # second request (reading the rotated one) renders afresh.
    assert rotated
    assert len(renders) == 2


@pytest.mark.django_db
def test_feed_lists_entry_again_once_restriction_removal_commits(client, feed_url, entry):
    restriction = restrict(entry)
    assert not lists(client.get(feed_url), entry)

    with TestCase.captureOnCommitCallbacks(execute=True):
        restriction.delete()

    assert lists(client.get(feed_url), entry)


@pytest.mark.django_db
def test_generation_rotates_only_after_restriction_commits(post):
    generation = feeds.feed_cache_generation()

    with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
        _create_restriction(post, "login")
        assert feeds.feed_cache_generation() == generation

    assert callbacks
    for callback in callbacks:
        callback()
    assert feeds.feed_cache_generation() != generation


def test_feed_cache_generation_is_created_once_and_reused():
    generation = feeds.feed_cache_generation()

    assert generation
    assert feeds.feed_cache_generation() == generation
    feeds.rotate_feed_cache_generation()
    assert feeds.feed_cache_generation() != generation


@pytest.mark.parametrize(
    ("added", "reread", "expected", "reads"),
    [(True, None, "candidate", 1), (False, "winner", "winner", 2), (False, None, "candidate", 2)],
)
def test_feed_cache_generation_uses_the_admitted_token(mocker, added, reread, expected, reads):
    response_cache = mocker.patch("cast.feeds._feed_response_cache").return_value
    response_cache.get.side_effect = [None, reread]
    response_cache.add.return_value = added
    mocker.patch("cast.feeds.uuid4").return_value.hex = "candidate"

    assert feeds.feed_cache_generation() == expected
    response_cache.add.assert_called_once_with(feeds.FEED_CACHE_GENERATION_KEY, "candidate", timeout=None)
    assert response_cache.get.call_args_list == [mocker.call(feeds.FEED_CACHE_GENERATION_KEY)] * reads


def test_feed_cache_key_prefix_keeps_the_configured_middleware_prefix(settings, mocker):
    settings.CACHE_MIDDLEWARE_KEY_PREFIX = "site-a"
    cache_page = mocker.patch("cast.feeds.cache_page", return_value=lambda view: view)
    view = feeds.restriction_aware_cache_page(60)(lambda request: "response")

    assert view("request") == "response"

    _, kwargs = cache_page.call_args
    assert kwargs["cache"] == "default"
    assert kwargs["key_prefix"] == f"site-a:cast-feed:{feeds.feed_cache_generation()}"


@pytest.fixture
def middleware_cache(settings, request):
    """Point ``CACHE_MIDDLEWARE_ALIAS`` to a cache of its own beside ``default``."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "feeds-default"},
        "feeds": {"BACKEND": f"django.core.cache.backends.{request.param}", "LOCATION": "feeds-middleware"},
    }
    settings.CACHE_MIDDLEWARE_ALIAS = "feeds"
    caches["default"].clear()
    caches["feeds"].clear()
    yield
    caches["default"].clear()
    caches["feeds"].clear()


def feed_keys(alias: str) -> list[str]:
    return [key for key in caches[alias]._cache if "cast-feed" in key]


@pytest.mark.django_db
@pytest.mark.usefixtures("middleware_cache")
@pytest.mark.parametrize("middleware_cache", ["locmem.LocMemCache"], indirect=True)
def test_feeds_are_stored_in_the_middleware_cache_only(client, feed_url):
    first = client.get(feed_url)
    second = client.get(feed_url)

    assert "Age" not in first
    assert "Age" in second  # served from the cache
    assert second.content == first.content
    assert len(feed_keys("feeds")) == 2  # the response and the headers it varies on
    assert feed_keys("default") == []


@pytest.mark.django_db
@pytest.mark.usefixtures("middleware_cache")
@pytest.mark.parametrize("middleware_cache", ["dummy.DummyCache"], indirect=True)
def test_dummy_middleware_cache_switches_the_feed_cache_off(client, feed_url):
    for _ in range(2):
        response = client.get(feed_url)
        assert response.status_code == 200
        assert "Age" not in response

    assert feed_keys("default") == []


@pytest.mark.django_db
def test_feed_leaves_django_in_one_piece(client, rf, feed_url, route, entry):
    kwargs = {"slug": entry.blog.slug} | ({"audio_format": "m4a"} if route.startswith("podcast_") else {})
    written = FEED_ROUTES[route]()(rf.get(feed_url), **kwargs)
    built = client.get(feed_url)
    cached = client.get(feed_url)

    assert len(list(written)) > 10
    assert "Age" in cached
    for response in built, cached:
        assert len(list(response)) == 1
        assert response.content == written.content
    headers = [(name, value) for name, value in cached.items() if name != "Age"]
    assert headers == list(built.items())

    not_modified = client.get(feed_url, headers={"if-none-match": built["ETag"]})
    assert (not_modified.status_code, not_modified.content) == (304, b"")
