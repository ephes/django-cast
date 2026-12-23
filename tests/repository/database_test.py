"""Repository projections must not mix independent sites with colliding IDs."""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connections, models
from wagtail.models import Collection, Locale, Page, Site

from cast.models import Audio, Contributor, Episode, EpisodeContributor, Podcast, Post, Season, Transcript
from cast.models.repository import FeedContext, PostQuerySnapshot, feed_posts


@pytest.fixture
def independent_podcasts(settings):
    class BuildRouter:
        alias = "default"

        def db_for_read(self, model, **hints):
            return self.alias

        db_for_write = db_for_read

    build_router = BuildRouter()
    settings.DATABASE_ROUTERS = [build_router]
    result = {}
    for alias in ("default", "migration_other"):
        build_router.alias = alias
        ContentType.objects.clear_cache()
        locale, _ = Locale.objects.get_or_create(language_code="en")
        owner = get_user_model().objects.create(pk=90001, username=f"{alias}-owner")
        collection = Collection.objects.create(pk=90001, name=alias, path="9999", depth=1, numchild=0)
        root = Page(
            pk=90001,
            title=alias,
            slug="synthetic-root",
            path="9999",
            depth=1,
            locale=locale,
            content_type=ContentType.objects.get_for_model(Page),
        )
        models.Model.save(root, using=alias)
        podcast = root.add_child(
            instance=Podcast(
                # Explicit IDs keep pages colliding on backends whose sequences
                # ignore explicit inserts (PostgreSQL), not only on SQLite.
                pk=90002,
                title=alias,
                template_base_dir="plain",
                slug="synthetic",
                owner=owner,
                locale=locale,
                content_type=ContentType.objects.get_for_model(Podcast),
            )
        )
        audio = Audio.objects.create(pk=90001, title=alias, collection=collection, user=owner)
        season = Season.objects.create(pk=90001, podcast=podcast, number=1, name=alias)
        episode = podcast.add_child(
            instance=Episode(
                pk=90003,
                title=alias,
                slug="episode",
                owner=owner,
                locale=locale,
                podcast_audio=audio,
                season=season,
                content_type=ContentType.objects.get_for_model(Episode),
            )
        )
        contributor = Contributor.objects.create(pk=90001, display_name=alias, slug="synthetic")
        EpisodeContributor.objects.create(pk=90001, episode=episode, contributor=contributor, role="host")
        transcript = Transcript.objects.create(pk=90001, audio=audio, collection=collection)
        result[alias] = (podcast, episode, transcript)
    settings.DATABASE_ROUTERS = []
    ContentType.objects.clear_cache()
    yield result
    ContentType.objects.clear_cache()


def refuse_default(execute, sql, params, many, context):
    raise AssertionError(f"Repository touched default: {sql}")


@pytest.mark.django_db(databases={"default", "migration_other"})
@pytest.mark.parametrize("model", [Post, Episode])
def test_snapshot_auxiliary_queries_follow_source(independent_podcasts, rf, monkeypatch, model):
    podcast, episode, transcript = independent_podcasts["migration_other"]
    # Wagtail's global URL registry is outside the repository data projection.
    monkeypatch.setattr(Post, "get_url", lambda *a, **kw: "/synthetic/episode/")
    monkeypatch.setattr(Post, "full_url", property(lambda self: "http://testserver/synthetic/episode/"))
    with connections["default"].execute_wrapper(refuse_default):
        snapshot = PostQuerySnapshot.create_from_post_queryset(
            request=rf.get("/"), site=None, queryset=model.objects.using("migration_other").filter(pk=episode.pk)
        )
        selected = snapshot.post_by_id[episode.pk]
        assert selected.title == "migration_other"
        assert selected.season.name == "migration_other"
        assert selected.visible_contributor_assignments[0].contributor.display_name == "migration_other"
        assert snapshot.transcript_by_audio_id[transcript.audio_id].pk == transcript.pk
        assert snapshot.podcast_audio_by_episode_id[episode.pk]._state.db == "migration_other"


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_public_restrictions_follow_selected_database(independent_podcasts):
    from wagtail.models import PageViewRestriction

    from cast.blog_index import unfiltered_published_posts

    podcast, episode, _ = independent_podcasts["migration_other"]
    PageViewRestriction.objects.using("default").create(page_id=episode.pk, restriction_type="login")
    with connections["default"].execute_wrapper(refuse_default):
        assert list(unfiltered_published_posts(podcast).values_list("pk", flat=True)) == [episode.pk]
        models.Model.save(PageViewRestriction(page=episode, restriction_type="login"), using="migration_other")
        assert not unfiltered_published_posts(podcast).exists()


@pytest.mark.django_db(databases={"default", "migration_other"})
@pytest.mark.parametrize("builder", ["snapshot", "feed"])
def test_repository_refuses_a_site_from_another_database(independent_podcasts, rf, builder):
    podcast, episode, _ = independent_podcasts["migration_other"]
    site = Site.objects.using("default").create(hostname="synthetic.invalid", root_page_id=90001)
    request = rf.get("/")
    request._wagtail_site = site
    with connections["default"].execute_wrapper(refuse_default):
        with pytest.raises(ValueError, match="source database"):
            if builder == "snapshot":
                PostQuerySnapshot.create_from_post_queryset(
                    request=request, site=site, queryset=Post.objects.using("migration_other").filter(pk=episode.pk)
                )
            else:
                FeedContext.create_from_django_models(
                    request=request, blog=podcast, post_queryset=feed_posts(podcast, is_podcast=True)
                )


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_snapshot_rebinds_a_replica_site_to_the_source_database(independent_podcasts, rf, monkeypatch):
    # A read-replica router can resolve the request site on another alias than
    # the page. When the source database holds the same site, use that copy.
    podcast, episode, _ = independent_podcasts["migration_other"]
    source_site = Site.objects.using("migration_other").create(hostname="synthetic.invalid", root_page_id=90001)
    replica_site = Site.objects.using("default").create(hostname="synthetic.invalid", root_page_id=90001)
    request = rf.get("/")
    request._wagtail_site = replica_site
    url_sites = []

    def get_url(self, *args, current_site=None, **kwargs):
        url_sites.append(current_site)
        return "/synthetic/episode/"

    # Wagtail's global URL registry is outside the repository data projection.
    monkeypatch.setattr(Post, "get_url", get_url)
    monkeypatch.setattr(Post, "full_url", property(lambda self: "http://testserver/synthetic/episode/"))
    monkeypatch.setattr(Page, "get_url", lambda *a, **kw: "/synthetic/")
    with connections["default"].execute_wrapper(refuse_default):
        snapshot = PostQuerySnapshot.create_from_post_queryset(
            request=request,
            site=replica_site,
            queryset=Post.objects.using("migration_other").filter(pk=episode.pk),
        )
        assert snapshot.post_by_id[episode.pk].title == "migration_other"
    assert url_sites
    assert all(site.pk == source_site.pk and site._state.db == "migration_other" for site in url_sites)


@pytest.mark.django_db(databases={"default", "migration_other"})
@pytest.mark.parametrize("is_podcast", [False, True])
def test_feed_selection_follows_blog_database(independent_podcasts, rf, monkeypatch, is_podcast):
    from cast.feeds import LatestEntriesFeed, PodcastFeed

    podcast, episode, _ = independent_podcasts["migration_other"]

    def capture(**kwargs):
        queryset = kwargs["post_queryset"]
        assert queryset.db == "migration_other"
        assert list(queryset.values_list("pk", "title")) == [(episode.pk, "migration_other")]
        return "repository"

    monkeypatch.setattr(FeedContext, "create_from_django_models", capture)
    monkeypatch.setattr("cast.feeds.get_default_template_base_dir", lambda request, base: base)
    feed = PodcastFeed() if is_podcast else LatestEntriesFeed()
    with connections["default"].execute_wrapper(refuse_default):
        assert feed.get_repository(rf.get("/"), podcast) == "repository"


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_last_build_date_fallback_follows_blog_database(independent_podcasts):
    podcast, episode, _ = independent_podcasts["migration_other"]
    stored = Episode.objects.using("migration_other").get(pk=episode.pk).visible_date
    with connections["default"].execute_wrapper(refuse_default):
        assert podcast.last_build_date == stored


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_feed_context_rebinds_a_replica_site_to_the_source_database(independent_podcasts, rf, monkeypatch):
    podcast, episode, _ = independent_podcasts["migration_other"]
    source_site = Site.objects.using("migration_other").create(hostname="synthetic.invalid", root_page_id=90001)
    replica_site = Site.objects.using("default").create(hostname="synthetic.invalid", root_page_id=90001)
    request = rf.get("/")
    request._wagtail_site = replica_site
    url_sites = []

    def get_url(self, *args, current_site=None, **kwargs):
        url_sites.append(current_site)
        return "/synthetic/"

    # Wagtail's global URL registry is outside the repository data projection.
    monkeypatch.setattr(Page, "get_url", get_url)
    monkeypatch.setattr(Post, "full_url", property(lambda self: "http://testserver/synthetic/episode/"))
    with connections["default"].execute_wrapper(refuse_default):
        repository = FeedContext.create_from_django_models(
            request=request,
            blog=podcast,
            post_queryset=Episode.objects.using("migration_other").filter(pk=episode.pk),
        )
        assert [post.pk for post in repository.post_queryset] == [episode.pk]
    assert repository.site.pk == source_site.pk
    assert repository.site._state.db == "migration_other"
    assert repository.root_nav_links == [("/synthetic/", "migration_other")]
    assert all(site is None or site._state.db == "migration_other" for site in url_sites)


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_blog_index_facet_counts_follow_blog_database(independent_podcasts):
    from django.http import QueryDict
    from taggit.models import Tag

    from cast.blog_index import create_blog_filterset
    from cast.models import PostCategory
    from cast.models.pages import PostTag

    podcast, episode, _ = independent_podcasts["migration_other"]
    for alias in ("default", "migration_other"):
        category = PostCategory.objects.using(alias).create(name=f"{alias} category", slug="synthetic-category")
        Post.categories.through.objects.using(alias).create(post_id=episode.pk, postcategory_id=category.pk)
        tag = Tag.objects.using(alias).create(name=f"{alias} tag", slug="synthetic-tag")
        PostTag.objects.using(alias).create(content_object_id=episode.pk, tag=tag)
    with connections["default"].execute_wrapper(refuse_default):
        filterset = create_blog_filterset(podcast, QueryDict(""))
        category_choices = filterset.form.fields["category_facets"].choices
        tag_choices = filterset.form.fields["tag_facets"].choices
    assert ("synthetic-category", "migration_other category (1)") in category_choices
    assert ("synthetic-tag", "migration_other tag (1)") in tag_choices


@pytest.mark.django_db(databases={"default", "migration_other"})
def test_snapshot_pins_base_and_specific_rows_to_initial_route(independent_podcasts, settings, rf, monkeypatch):
    _, episode, _ = independent_podcasts["migration_other"]

    class ChangingPostRouter:
        route = "migration_other"

        def db_for_read(self, model, **hints):
            if model is Post:
                alias, self.route = self.route, "default"
                return alias
            return None

    settings.DATABASE_ROUTERS = [ChangingPostRouter()]
    monkeypatch.setattr(Post, "get_url", lambda *a, **kw: "/synthetic/episode/")
    monkeypatch.setattr(Post, "full_url", property(lambda self: "http://testserver/synthetic/episode/"))

    snapshot = PostQuerySnapshot.create_from_post_queryset(
        request=rf.get("/"), site=None, queryset=Post.objects.filter(pk=episode.pk)
    )

    assert snapshot.owner_username_by_id[episode.pk] == "migration_other-owner"
    assert [post._state.db for post in snapshot.queryset] == ["migration_other"]
    assert snapshot.post_by_id[episode.pk].season.name == "migration_other"
    assert snapshot.podcast_audio_by_episode_id[episode.pk].title == "migration_other"
