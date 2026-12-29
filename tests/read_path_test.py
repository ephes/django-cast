"""Public pages and feeds load each thing once, straight from the Django models."""

import json

import pytest
from django.db import connection
from django.http import QueryDict
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from wagtail.models import PageViewRestriction

from cast.blog_index import create_blog_filterset, public_posts, unfiltered_published_posts
from cast.context_processors import site_template_base_dir
from cast.devdata import create_image
from cast.feeds import LatestEntriesFeed, PodcastFeed
from cast.models import Episode, Post, PostCategory
from cast.models.pages import SOCIAL_COVER_RENDITION_SPEC
from cast.models.repository import BlogIndexContext, PostDetailContext
from cast.wagtail_hooks import PageLinkHandlerWithCache
from tests.factories import EpisodeFactory, PostFactory

pytestmark = pytest.mark.django_db


def page_link(pk, before=""):
    return f'<p><a {before}id="{pk}" linktype="page">link</a></p>'


def body_of(*blocks):
    return json.dumps([{"type": "overview", "value": [{"type": kind, "value": value} for kind, value in blocks]}])


def count_queries(client, url):
    client.get(url)  # fills the caches of Wagtail and Django
    with CaptureQueriesContext(connection) as queries:
        assert client.get(url).status_code == 200
    return len(queries)


class TestPostDetail:
    def test_queries_do_not_grow_with_images_galleries_and_links(self, client, blog):
        def post_with(number, slug):
            images = [create_image() for _ in range(number)]
            gallery = {"layout": "default", "gallery": [{"type": "item", "value": image.pk} for image in images]}
            blocks = [("image", image.pk) for image in images] + [("gallery", gallery)]
            blocks += [("paragraph", page_link(other.pk)) for other in linked[:number]]
            post = PostFactory(owner=blog.owner, parent=blog, title=slug, slug=slug, body=body_of(*blocks))
            assert post.images.count() == post.gallery_images.count() == number
            return post

        linked = [PostFactory(owner=blog.owner, parent=blog, title=f"L{i}", slug=f"linked-{i}") for i in range(4)]

        assert count_queries(client, post_with(1, "few").get_url()) == count_queries(
            client, post_with(4, "many").get_url()
        )

    def test_blog_is_not_loaded_again_when_the_parent_is_the_blog(self, episode, django_assert_num_queries):
        podcast = episode.podcast
        [child] = Episode.objects.child_of(podcast)
        child._cached_parent_obj = podcast
        with django_assert_num_queries(0):
            assert child.blog is podcast

    def test_blog_of_a_plain_parent_page(self, post):
        assert Post.objects.get(pk=post.pk).blog == post.get_parent().blog


class TestLists:
    def test_podcast_lists_offer_tags_and_categories_to_themes(self, rf, episode):
        episode.tags.add("python")
        episode.categories.add(PostCategory.objects.create(name="Tips", slug="tips"))
        episode.save()

        repository = BlogIndexContext.create_from_django_models(rf.get("/"), episode.podcast)

        [listed] = repository.pagination_context["object_list"]
        assert isinstance(listed, Episode)
        assert [tag.name for tag in listed.tags.all()] == ["python"]
        assert [category.name for category in listed.categories.all()] == ["Tips"]

    def test_listed_posts_carry_their_cover_and_only_the_account_name(
        self, rf, post, image, django_assert_num_queries
    ):
        post.owner.email = "owner@example.com"
        post.owner.save()
        post.cover_image = image
        post.save()

        repository = BlogIndexContext.create_from_django_models(rf.get("/"), post.blog)

        [listed] = repository.pagination_context["object_list"]
        assert (listed.owner.username, listed.owner.email, listed.owner.pk) == (post.owner.username, "", None)
        with django_assert_num_queries(0):
            assert listed.cover_image == image
        assert listed.cover_image_url == image.renditions.get(filter_spec="max-512x512|format-webp").url

    def test_player_facade_in_lists_shows_the_rendition_of_the_players(self, rf, episode, image):
        episode.cover_image = image
        episode.save()
        repository = BlogIndexContext.create_from_django_models(rf.get("/"), episode.podcast)
        [listed] = repository.pagination_context["object_list"]

        html = render_to_string(
            "cast/audio/audio.html",
            {"value": episode.podcast_audio, "page": listed, "podlove_load_mode": "facade"},
        )

        assert f'<img src="{image.renditions.get().url}"' in html
        assert image.renditions.get().filter_spec == "max-512x512|format-webp"
        assert image.file.url not in html

    def test_feed_entries_make_no_social_card_rendition(self, client, post, image, use_dummy_cache_backend):
        post.cover_image = image
        post.save()
        assert client.get(f"/cast/{post.blog.slug}/feed/rss.xml").status_code == 200
        assert not image.renditions.filter(filter_spec=SOCIAL_COVER_RENDITION_SPEC).exists()

    def test_queries_do_not_grow_with_the_listed_episodes(self, client, podcast, audio, blog, settings):
        settings.POST_LIST_PAGINATION = 10

        def add_episodes(start, stop):
            for number in range(start, stop):
                EpisodeFactory(
                    owner=podcast.owner,
                    parent=podcast,
                    title=f"Episode {number}",
                    slug=f"episode-{number}",
                    podcast_audio=audio,
                    body=body_of(("image", create_image().pk), ("paragraph", page_link(blog.pk))),
                )

        add_episodes(0, 2)
        few = count_queries(client, podcast.get_url())
        add_episodes(2, 6)
        assert count_queries(client, podcast.get_url()) == few

    def test_restrictions_are_read_once_per_request(self, rf, post, django_assert_num_queries):
        private = PostFactory(owner=post.owner, parent=post.blog, title="Private", slug="private")
        PageViewRestriction.objects.create(page=private, restriction_type=PageViewRestriction.LOGIN)
        request = rf.get("/")
        with django_assert_num_queries(2):
            assert list(unfiltered_published_posts(post.blog, request)) == [post]
        with django_assert_num_queries(1):
            assert list(public_posts(Post.objects.live(), request)) == [post]

        # Another request, and a caller without one, see a change at once.
        PageViewRestriction.objects.create(page=post.blog, restriction_type=PageViewRestriction.LOGIN)
        assert not unfiltered_published_posts(post.blog, rf.get("/")).exists()
        assert not unfiltered_published_posts(post.blog).exists()

    @pytest.mark.django_db(databases={"default", "migration_other"})
    def test_restrictions_are_kept_per_database(self, rf, post, django_assert_num_queries):
        PageViewRestriction.objects.create(page=post, restriction_type=PageViewRestriction.LOGIN)
        request = rf.get("/")
        with django_assert_num_queries(1):
            assert "NOT" in str(public_posts(Post.objects.all(), request).query)
            assert "NOT" not in str(public_posts(Post.objects.using("migration_other"), request).query)
            assert "NOT" in str(public_posts(Post.objects.all(), request).query)

    @pytest.mark.parametrize("feed_class", [LatestEntriesFeed, PodcastFeed])
    def test_feeds_read_restrictions_once(self, rf, episode, feed_class):
        with CaptureQueriesContext(connection) as queries:
            feed_class().get_repository(rf.get("/"), episode.podcast)
        assert sum("pageviewrestriction" in query["sql"] for query in queries) == 1

    def test_lists_and_feeds_use_the_description_of_images(self, client, post, image, use_dummy_cache_backend):
        image.description = "What the picture shows"
        image.save()
        post.body = body_of(("image", image.pk))
        post.save(sync_media=True)
        for url in (post.blog.get_url(), f"/cast/{post.blog.slug}/feed/rss.xml"):
            assert "What the picture shows" in client.get(url).content.decode()

    def test_facet_groups_stay_visible_without_posts(self, rf, post):
        fields = BlogIndexContext.create_from_django_models(rf.get("/"), post.blog).filterset.form.fields
        assert list(fields["category_facets"].choices) == [("", "---------")]


class TestFacets:
    def test_a_post_counts_once_for_each_facet(self, episode):
        other = EpisodeFactory(
            owner=episode.owner,
            parent=episode.podcast,
            title="Other",
            slug="other",
            podcast_audio=episode.podcast_audio,
            body=[],
        )
        tips = PostCategory.objects.create(name="Tips", slug="tips")
        PostCategory.objects.create(name="Unused", slug="unused")
        for item in (episode, other):
            item.categories.add(tips)
            item.tags.add("python", f"tag {item.slug}")
            item.save()

        filterset = create_blog_filterset(episode.podcast, QueryDict("tag_facets=python&o=visible_date"))

        assert filterset.filters["category_facets"].facet_counts == {"tips": ("Tips", 2)}
        assert filterset.filters["tag_facets"].facet_counts == {
            "python": ("python", 2),
            f"tag-{episode.slug}": (f"tag {episode.slug}", 1),
            "tag-other": ("tag other", 1),
        }


class TestPageLinks:
    def test_prime_resolves_the_links_of_all_paragraphs_together(self, blog, django_assert_max_num_queries):
        linked = [PostFactory(owner=blog.owner, parent=blog, title=f"L{i}", slug=f"linked-{i}") for i in range(3)]
        links = [page_link(linked[0].pk), page_link(linked[1].pk, before='title="x" '), page_link(99999)]
        body = json.dumps(
            [
                {"type": "overview", "value": [{"type": "paragraph", "value": link} for link in links]},
                {"type": "detail", "value": [{"type": "paragraph", "value": page_link(linked[2].pk)}]},
            ]
        )
        post = PostFactory(owner=blog.owner, parent=blog, title="Links", slug="links", body=body)
        PageLinkHandlerWithCache.clear_cache()

        with django_assert_max_num_queries(4):
            PageLinkHandlerWithCache.prime([post])

        assert dict(PageLinkHandlerWithCache.cache) == {**{page.pk: page.url for page in linked}, 99999: None}
        assert PageLinkHandlerWithCache.absolute_cache[linked[2].pk] == linked[2].full_url

    def test_prime_without_unknown_links_needs_no_query(self, post, django_assert_num_queries):
        post.body = body_of(("paragraph", page_link(post.pk)))
        PageLinkHandlerWithCache.clear_cache()
        PageLinkHandlerWithCache.cache_url(post.pk, "/known/", "https://example.com/known/")
        with django_assert_num_queries(0):
            PageLinkHandlerWithCache.prime([post])
        assert PageLinkHandlerWithCache.cache[post.pk] == "/known/"


def test_theme_context_is_built_once_until_a_page_sets_its_theme(rf, post):
    request = rf.get("/")
    request.session = {}
    first = site_template_base_dir(request)
    assert site_template_base_dir(request) is first

    request.cast_site_template_base_dir = "plain"
    assert site_template_base_dir(request)["cast_base_template"] == "cast/plain/base.html"


def test_detail_context_shares_the_audio_of_the_body_and_the_episode(rf, episode):
    episode.audios.add(episode.podcast_audio)
    episode = Episode.objects.get(pk=episode.pk)
    repository = PostDetailContext.create_from_django_models(rf.get("/"), episode)
    assert episode.podcast_audio is repository.audio_by_id[episode.podcast_audio_id]
