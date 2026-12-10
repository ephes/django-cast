from datetime import datetime, timezone

import pytest
from wagtail.models import Page, PageViewRestriction

from cast.models import Blog, Post
from tests.factories import PostFactory

OLD = datetime(2026, 2, 26, tzinfo=timezone.utc)
NEW = datetime(2026, 10, 16, tzinfo=timezone.utc)
NEWER = datetime(2026, 11, 1, tzinfo=timezone.utc)

pytestmark = pytest.mark.django_db


def _set_published(page, when):
    Page.objects.filter(pk=page.pk).update(last_published_at=when)


def _lastmod(blog, rf):
    blog = Blog.objects.get(pk=blog.pk)
    return blog.get_sitemap_urls(rf.get("/"))[0]["lastmod"]


def test_blog_lastmod_is_the_newest_post(blog, post, rf):
    _set_published(blog, OLD)
    _set_published(post, NEW)

    assert _lastmod(blog, rf) == NEW


def test_blog_keeps_its_own_lastmod_when_it_is_newer(blog, post, rf):
    _set_published(blog, NEWER)
    _set_published(post, NEW)

    assert _lastmod(blog, rf) == NEWER


def test_blog_lastmod_ignores_drafts_and_restricted_posts(blog, post, rf):
    _set_published(blog, OLD)
    _set_published(post, OLD)
    draft = PostFactory(owner=blog.owner, parent=blog, title="draft", slug="draft", body="[]")
    Post.objects.filter(pk=draft.pk).update(live=False, last_published_at=NEWER)
    restricted = PostFactory(owner=blog.owner, parent=blog, title="private", slug="private", body="[]")
    _set_published(restricted, NEWER)
    PageViewRestriction.objects.create(page=restricted, restriction_type=PageViewRestriction.LOGIN)

    assert _lastmod(blog, rf) == OLD


def test_blog_without_posts_keeps_the_wagtail_lastmod(blog, rf):
    _set_published(blog, OLD)

    assert _lastmod(blog, rf) == OLD
