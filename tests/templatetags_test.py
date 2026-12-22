import re
from types import SimpleNamespace

import pytest
from django.http import QueryDict
from django.template import Context, Template
from django.test import RequestFactory

from cast.filters import PostFilterset, get_active_facets, has_active_filters
from cast.models import PostCategory
from cast.templatetags.cast_extras import cast_gallery_id

# --- remove_filter_url template tag tests ---


def _render_remove_filter_url(request, param_name):
    """Helper: render {% remove_filter_url param_name %} in a template."""
    template = Template("{% load cast_extras %}{% remove_filter_url param_name %}")
    context = Context({"request": request, "param_name": param_name})
    return template.render(context)


def test_remove_filter_url_removes_param():
    factory = RequestFactory()
    request = factory.get("/blog/", {"search": "django", "tag_facets": "python"})
    result = _render_remove_filter_url(request, "search")
    assert "search=" not in result
    assert "tag_facets=python" in result


def test_remove_filter_url_also_removes_page():
    factory = RequestFactory()
    request = factory.get("/blog/", {"search": "django", "page": "3"})
    result = _render_remove_filter_url(request, "search")
    assert "search=" not in result
    assert "page=" not in result


def test_remove_filter_url_returns_path_when_no_params_left():
    factory = RequestFactory()
    request = factory.get("/blog/", {"search": "django"})
    result = _render_remove_filter_url(request, "search")
    assert result == "/blog/"


def test_remove_filter_url_preserves_other_params():
    factory = RequestFactory()
    request = factory.get("/blog/", {"search": "django", "o": "visible_date", "tag_facets": "python"})
    result = _render_remove_filter_url(request, "o")
    assert "o=" not in result
    assert "search=django" in result
    assert "tag_facets=python" in result


# --- cast_gallery_id template tag tests ---


@pytest.mark.parametrize(
    "make_block", [lambda block_id: {"id": block_id}, lambda block_id: SimpleNamespace(id=block_id)]
)
def test_cast_gallery_id_keeps_streamfield_block_ids(make_block):
    block_id = "0b8f6a3e-3f0e-4c55-9a59-0f7f4a8c2d11"
    assert cast_gallery_id(Context(), make_block(block_id)) == block_id


@pytest.mark.parametrize(
    "block",
    [None, {"id": None}, {"id": ""}, {"id": 7}, {"id": "a" * 65}, {"id": 'x" onclick="alert(1)'}, "INVALID"],
)
def test_cast_gallery_id_derives_a_stable_id_for_rejected_block_ids(block):
    context = Context({"image_pks": "7,3", "gallery_entries": [{"caption": ""}, {"caption": "Second"}]})
    gallery_id = cast_gallery_id(context, block)
    assert re.fullmatch(r"auto-[0-9a-f]{16}", gallery_id)
    assert cast_gallery_id(context, block) == gallery_id
    assert cast_gallery_id(Context({"image_pks": "7,4"}), block) != gallery_id
    assert (
        cast_gallery_id(Context({"image_pks": "7,3", "gallery_entries": [{"caption": "Other"}]}), block) != gallery_id
    )


# --- get_active_facets helper tests ---


@pytest.fixture
def post_with_tag_and_category(post):
    post.tags.add("python")
    category = PostCategory.objects.create(name="Today I Learned", slug="til")
    post.categories.add(category)
    post.save()
    return post


@pytest.mark.django_db
class TestGetActiveFacets:
    def test_empty_request_returns_no_facets(self, post):
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict(""), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/")
        result = get_active_facets(filterset, request)
        assert result == []

    def test_tag_facet_returns_display_value(self, post):
        post.tags.add("python")
        post.save()
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("tag_facets=python"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"tag_facets": "python"})
        result = get_active_facets(filterset, request)
        assert len(result) == 1
        assert result[0]["param_name"] == "tag_facets"
        assert result[0]["label"] == "Tag"
        # display_value should include the count from the facet label
        assert "python" in result[0]["display_value"]

    def test_category_facet_returns_display_value(self, post):
        category = PostCategory.objects.create(name="Today I Learned", slug="til")
        post.categories.add(category)
        post.save()
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("category_facets=til"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"category_facets": "til"})
        result = get_active_facets(filterset, request)
        assert len(result) == 1
        assert result[0]["param_name"] == "category_facets"
        assert result[0]["label"] == "Category"
        assert "Today I Learned" in result[0]["display_value"]

    def test_date_facet_returns_display_value(self, post):
        queryset = post.blog.unfiltered_published_posts
        date_str = post.visible_date.strftime("%Y-%m")
        filterset = PostFilterset(QueryDict(f"date_facets={date_str}"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"date_facets": date_str})
        result = get_active_facets(filterset, request)
        assert len(result) == 1
        assert result[0]["param_name"] == "date_facets"
        assert result[0]["label"] == "Date"
        assert date_str in result[0]["display_value"]

    def test_multiple_active_facets(self, post_with_tag_and_category):
        post = post_with_tag_and_category
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("tag_facets=python&category_facets=til"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"tag_facets": "python", "category_facets": "til"})
        result = get_active_facets(filterset, request)
        assert len(result) == 2
        param_names = {r["param_name"] for r in result}
        assert param_names == {"tag_facets", "category_facets"}

    def test_facet_not_in_form_fields_is_skipped(self, post):
        queryset = post.blog.unfiltered_published_posts
        # tag_facets field gets removed when no tags exist and the value is invalid
        filterset = PostFilterset(QueryDict("tag_facets=not a slug"), queryset=queryset)
        assert "tag_facets" not in filterset.form.fields
        factory = RequestFactory()
        request = factory.get("/blog/", {"tag_facets": "not a slug"})
        result = get_active_facets(filterset, request)
        assert result == []

    def test_field_without_choices_uses_raw_value(self, post):
        """When a field has no choices attribute, the raw value is used as display."""
        post.tags.add("python")
        post.save()
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("tag_facets=python"), queryset=queryset)
        # Replace the field with a simple mock object that has no choices attribute
        from unittest.mock import MagicMock

        mock_field = MagicMock(spec=[])  # empty spec = no attributes
        filterset.form.fields["tag_facets"] = mock_field
        factory = RequestFactory()
        request = factory.get("/blog/", {"tag_facets": "python"})
        result = get_active_facets(filterset, request)
        assert len(result) == 1
        assert result[0]["display_value"] == "python"


@pytest.mark.django_db
class TestHasActiveFilters:
    def test_no_params_returns_false(self, post):
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict(""), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/")
        assert has_active_filters(filterset, request) is False

    def test_page_only_returns_false(self, post):
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("page=2"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"page": "2"})
        assert has_active_filters(filterset, request) is False

    def test_search_param_returns_true(self, post):
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("search=django"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"search": "django"})
        assert has_active_filters(filterset, request) is True

    def test_ordering_param_returns_true(self, post):
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("o=visible_date"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"o": "visible_date"})
        assert has_active_filters(filterset, request) is True

    def test_tag_facet_returns_true(self, post):
        post.tags.add("python")
        post.save()
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict("tag_facets=python"), queryset=queryset)
        factory = RequestFactory()
        request = factory.get("/blog/", {"tag_facets": "python"})
        assert has_active_filters(filterset, request) is True


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
@pytest.mark.parametrize("kind", ["blog", "podcast", "restricted", "other", "unicode", "none"])
def test_feed_alternates_in_theme_head(theme, kind, blog, podcast, rf):
    from bs4 import BeautifulSoup
    from django.template.loader import render_to_string
    from wagtail.models import PageViewRestriction

    from cast.models import Blog

    context = {"request": rf.get("/")}
    if kind == "podcast":
        context["blog"] = Blog.objects.get(pk=podcast.pk)  # Episode detail receives the parent Blog row.
    elif kind != "none":
        context["blog"] = blog
    if kind == "restricted":
        PageViewRestriction.objects.create(page=blog, restriction_type="login")
    elif kind == "unicode":
        blog.slug = "küche"
    elif kind == "other":
        blog.slug = podcast.slug

    head = BeautifulSoup(render_to_string(f"cast/{theme}/base.html", context), "html.parser").head
    links = [(link["type"], link["href"]) for link in head.select('link[rel="alternate"]')]
    expected = []
    if kind in {"podcast", "blog"}:
        prefix = f"http://testserver/cast/{context['blog'].slug}/feed/"
        if kind == "podcast":
            expected.extend(("application/rss+xml", prefix + f"podcast/{fmt}/rss.xml") for fmt in ("mp3", "m4a"))
        expected.extend([("application/rss+xml", prefix + "rss.xml"), ("application/atom+xml", prefix + "atom.xml")])
    assert links == expected


@pytest.mark.django_db
def test_feed_alternates_skip_routes_missing_from_the_urlconf(podcast, rf, mocker):
    from django.urls import NoReverseMatch

    from cast import site_lookup
    from cast.models import Blog
    from cast.templatetags.cast_extras import cast_feed_alternates

    reverse = site_lookup.reverse

    def reverse_without_atom(name, *args, **kwargs):
        if name == "cast:latest_entries_atom_feed":
            raise NoReverseMatch(name)
        return reverse(name, *args, **kwargs)

    mocker.patch.object(site_lookup, "reverse", side_effect=reverse_without_atom)
    context = {"request": rf.get("/"), "blog": Blog.objects.get(pk=podcast.pk)}
    labels = [label for _, label, _ in cast_feed_alternates(context)["feeds"]]
    assert labels == ["Podcast, MP3", "Podcast, M4A", "Blog, RSS"]


@pytest.mark.django_db
def test_feed_alternates_ignore_blogs_from_another_database(blog, rf):
    from cast.site_lookup import public_feed_alternates

    request = rf.get("/")
    assert public_feed_alternates(request, blog) is not None
    blog._state.db = "migration_other"  # same pk, but not the row the feed routes would serve
    assert public_feed_alternates(request, blog) is None
