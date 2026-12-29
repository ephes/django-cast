from datetime import datetime
from urllib.parse import parse_qs, urlencode

import pytest
from bs4 import BeautifulSoup
from django.http import QueryDict
from django.utils import timezone
from django.utils.timezone import make_aware

from cast.filters import CountFacetWidget, DateFacetChoicesMixin, PostFilterset, SlugChoicesField
from cast.models import Post, PostCategory
from tests.factories import PostFactory

SCANNER_SEARCH_PAYLOAD = "-9399862) UNION ALL SELECT CONCAT('a','b'),NULL,NULL -- -"


def querydict_with_search(search_value: str) -> QueryDict:
    querydict = QueryDict("", mutable=True)
    querydict["search"] = search_value
    return querydict


def test_count_facet_widget_render():
    cfw = CountFacetWidget()
    cfw.choices = [("foo", ("bar", "baz"))]
    cfw.data = {}
    html = cfw.render("foo", "bar")  # noqa pycharm warning about template not found
    assert "foo" in html
    assert "bar" in html
    assert "baz" in html


def test_count_facet_widget_if_options(mocker):
    mocker.patch("cast.filters.CountFacetWidget.render_options", return_value=False)
    cfw = CountFacetWidget()
    html = cfw.render("foo", "bar")  # noqa pycharm warning about template not found
    assert "foo" not in html


def test_active_pagination_is_removed_from_count_facet_filter():
    cfw = CountFacetWidget()
    cfw.data = QueryDict("page=3")
    option = cfw.render_option("name", set(), "value", "label")
    assert "page=3" not in option


@pytest.mark.parametrize(
    "query",
    ["", "tag_facets=old", "a=1&tag_facets=old&b=x%26y&b=&page=2&search=%C3%BC+%2B", "o=-visible_date&page=3"],
)
@pytest.mark.parametrize("plain_dict", [False, True])
def test_facet_link_replaces_its_own_value_in_place(query, plain_dict):
    data = QueryDict(query)
    expected = QueryDict(query, mutable=True)
    if plain_dict:
        data = data.dict()
        expected = QueryDict("", mutable=True)
        expected.update(data)
    expected.pop("page", None)
    cfw = CountFacetWidget()
    cfw.data = data
    for value in ("new & \u00fc", ""):  # the second option reuses the rest of the query string
        expected["tag_facets"] = value
        [link] = BeautifulSoup(cfw.render_option("tag_facets", set(), value, "label"), "html.parser").select("a")
        assert link["href"] == f"?{expected.urlencode()}"


def test_selected_count_facet_is_in_hidden_input():
    cfw = CountFacetWidget()
    cfw.data = QueryDict("date_facets=2018-12")
    option = cfw.render_option("date_facets", {"2018-12"}, "2018-12", "2018-12 (3)")
    assert '<input type="hidden" name="date_facets" value="2018-12">' in option


def test_count_facet_widget_escapes_label_and_hidden_value():
    cfw = CountFacetWidget()
    cfw.data = QueryDict("tag_facets=bad%22%20onclick%3D%22alert(1)")
    option = cfw.render_option(
        "tag_facets",
        {'bad" onclick="alert(1)'},
        'bad" onclick="alert(1)',
        '<img src=x onerror="alert(1)"> (1)',
    )

    assert "<img" not in option
    assert 'onerror="' not in option
    assert 'onclick="' not in option
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt; (1)" in option
    assert 'value="bad&quot; onclick=&quot;alert(1)"' in option


@pytest.mark.parametrize(
    "value, is_valid",
    [
        (None, False),
        ("", False),
        ("foo", True),  # happy path
        ("foo bar", False),  # no spaces
    ],
)
def test_validate_category_facet_choice(value, is_valid):
    field = SlugChoicesField()
    assert field.valid_value(value) == is_valid


@pytest.fixture
def post_with_tag(post):
    post.tags.add("tag")
    post.save()
    return post


@pytest.fixture
def post_with_category(post):
    category = PostCategory.objects.create(name="Today I Learned", slug="til")
    post.categories.add(category)
    post.save()  # yes, this is required
    post.category = category
    return post


@pytest.fixture()
def another_post(post, body):
    blog = post.blog
    another_post = PostFactory(owner=blog.owner, parent=blog, title="another post", slug="another-post", body=body)
    another_post.save()
    return another_post


@pytest.mark.django_db
class TestPostFilterset:
    def test_data_is_none(self):
        filterset = PostFilterset(data=None)
        assert filterset.data == QueryDict("")

    def test_queryset_is_none(self):
        filterset = PostFilterset(None, queryset=None)
        assert filterset.qs.count() == 0

    def test_no_posts_no_date_facets(self):
        # given a filterset with no posts
        queryset = Post.objects.none()
        # when the facet counts are fetched
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then there are no date facets
        assert filterset.filters["date_facets"].facet_counts == {}

    def test_post_is_counted_in_date_facets(self, post):
        # given a queryset with a post
        queryset = post.blog.unfiltered_published_posts
        # when the facet counts are fetched
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then the post is counted in the date facets
        date_facets = filterset.filters["date_facets"].facet_counts
        local_visible_date = timezone.localtime(post.visible_date)
        date_month_post = make_aware(datetime(local_visible_date.year, local_visible_date.month, 1))
        assert date_facets[date_month_post] == 1

    def test_post_is_counted_in_date_facets_when_in_search_result(self, post):
        # given a queryset with a post
        queryset = post.blog.unfiltered_published_posts
        # when the queryset is filtered by the posts title
        querydict = QueryDict(f"search={post.title}")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then the post is in the queryset
        assert post in filterset.qs
        # and the post is counted in the date facets
        date_facets = filterset.filters["date_facets"].facet_counts
        local_visible_date = timezone.localtime(post.visible_date)
        date_month_post = make_aware(datetime(local_visible_date.year, local_visible_date.month, 1))
        assert date_facets[date_month_post] == 1

    def test_post_is_counted_in_date_facets_when_not_in_search_result(self, post):
        # given a queryset with a post
        queryset = post.blog.unfiltered_published_posts
        # when the queryset is filtered by a query that does not match the post
        querydict = QueryDict("search=not_in_title")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then the post is not in the queryset
        assert post not in filterset.qs
        # and the post is not counted in the date facets
        date_facets = filterset.filters["date_facets"].facet_counts
        assert date_facets == {}

    @pytest.mark.parametrize(
        "search_value",
        [
            SCANNER_SEARCH_PAYLOAD,
            "-",
            "--",
            "foo-",
            "-foo",
            "\x00foo",
            "x" * 10_000,
        ],
    )
    def test_malformed_search_input_does_not_raise_when_evaluated(self, post, search_value):
        queryset = post.blog.unfiltered_published_posts
        querydict = querydict_with_search(search_value)

        filterset = PostFilterset(querydict, queryset=queryset)

        list(filterset.qs)

    @pytest.mark.parametrize("search_value", ["-", "--"])
    def test_empty_normalized_search_returns_no_public_results(self, post, search_value):
        queryset = post.blog.unfiltered_published_posts
        querydict = querydict_with_search(search_value)

        filterset = PostFilterset(querydict, queryset=queryset)

        assert list(filterset.qs) == []

    def test_null_byte_search_input_is_stripped(self, post):
        queryset = post.blog.unfiltered_published_posts
        querydict = querydict_with_search(f"\x00{post.title}")

        filterset = PostFilterset(querydict, queryset=queryset)

        assert post in filterset.qs

    def test_post_is_counted_in_category_facets(self, post_with_category):
        # given a queryset with a post in a category
        post = post_with_category
        queryset = post.blog.unfiltered_published_posts
        # when the facet counts are fetched
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then the post is counted in the category facets
        category_facets = filterset.filters["category_facets"].facet_counts
        assert category_facets[post.category.slug] == ("Today I Learned", 1)

    def test_posts_are_filtered_by_category_facet(self, post_with_category, another_post):
        # given a queryset with a post in a category and another post without a category
        post = post_with_category
        blog = post.blog
        # when the posts are filtered by the category
        queryset = blog.unfiltered_published_posts
        querydict = QueryDict("category_facets=til")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then the post without a category is not in the queryset
        assert another_post not in filterset.qs
        assert filterset.qs.count() == 1

    def test_posts_are_filtered_and_wise_by_multiple_categories(self, post, another_post):
        # given a queryset containing two posts being in one category and one of the posts is
        # in an additional category

        # first post
        category = PostCategory.objects.create(name="Today I Learned", slug="til")
        post.categories.add(category)
        another_category = PostCategory.objects.create(name="Additional Category", slug="additional_category")
        post.categories.add(another_category)
        post.save()

        # second post
        blog = post.blog
        another_post.categories.add(category)
        another_post.save()
        queryset = blog.unfiltered_published_posts

        # when the posts are filtered by both categories
        querydict = QueryDict("category_facets=til&category_facets=additional_category")
        filterset = PostFilterset(querydict, queryset=queryset)

        # then the post without the additional category is not in the queryset
        # but the post with both categories is in the queryset
        assert post in filterset.qs
        assert another_post not in filterset.qs
        assert filterset.qs.count() == 1

    def test_posts_are_filtered_by_tag_facet(self, post, another_post):
        # given a queryset with a tagged post and another post without this tag
        post.tags.add("tag")
        post.save()
        # use a tag where name and slug are different to test that the slug is used
        [tag] = post.tags.all()
        tag.slug = "foobar"
        tag.save()
        # when the posts are filtered by the tag
        queryset = post.blog.unfiltered_published_posts
        querydict = QueryDict(f"tag_facets={tag.slug}")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then the untagged post is not in the queryset
        assert another_post not in filterset.qs
        assert filterset.qs.count() == 1

    def test_posts_are_filtered_by_a_tag_with_an_umlaut(self, client, post, another_post):
        post.tags.add("Bücher")
        post.save()

        response = client.get(post.blog.url, {"tag_facets": "bücher"})

        assert [found.pk for found in response.context["object_list"]] == [post.pk]

    def test_tag_facet_counts_reflect_category_filtered_queryset(self, post, another_post):
        # given two posts in different categories, each carrying a different tag
        til = PostCategory.objects.create(name="Today I Learned", slug="til")
        weeknotes = PostCategory.objects.create(name="Weeknotes", slug="weeknotes")
        post.categories.add(til)
        post.tags.add("python")
        post.save()
        another_post.categories.add(weeknotes)
        another_post.tags.add("django")
        another_post.save()
        # when the queryset is narrowed by one category facet
        queryset = post.blog.unfiltered_published_posts
        querydict = QueryDict("category_facets=til")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then only the remaining post is in the queryset
        assert list(filterset.qs) == [post]
        # and the tag facet counts reflect that filtered queryset only
        tag_facets = filterset.filters["tag_facets"].facet_counts
        assert tag_facets == {"python": ("python", 1)}

    def test_category_facet_counts_reflect_tag_filtered_queryset(self, post, another_post):
        # given two posts in different categories, each carrying a different tag
        til = PostCategory.objects.create(name="Today I Learned", slug="til")
        weeknotes = PostCategory.objects.create(name="Weeknotes", slug="weeknotes")
        post.categories.add(til)
        post.tags.add("python")
        post.save()
        another_post.categories.add(weeknotes)
        another_post.tags.add("django")
        another_post.save()
        # when the queryset is narrowed by one tag facet
        queryset = post.blog.unfiltered_published_posts
        querydict = QueryDict("tag_facets=python")
        filterset = PostFilterset(querydict, queryset=queryset)
        # then only the remaining post is in the queryset
        assert list(filterset.qs) == [post]
        # and the category facet counts reflect that filtered queryset only
        category_facets = filterset.filters["category_facets"].facet_counts
        assert category_facets == {"til": ("Today I Learned", 1)}

    def test_fields_without_facets_having_some_posts_get_removed(self, post):
        # given a queryset without a post having a category or tag
        queryset = post.blog.unfiltered_published_posts
        # when the facet counts are fetched
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then the category and tag facet are not in the filterset form
        assert "category_facets" not in filterset.form.fields
        assert "tag_facets" not in filterset.form.fields

    @pytest.mark.parametrize("suffix", ["", "&o=unknown"])
    def test_active_facets_stay_in_the_form_without_results(self, post_with_category, suffix):
        # given a search without results below an active date, category and tag
        post = post_with_category
        post.tags.add("tag")
        post.save()
        month = timezone.localtime(post.visible_date).strftime("%Y-%m")
        active = {"date_facets": month, "category_facets": "til", "tag_facets": "tag"}
        querydict = QueryDict(f"search=not_in_title&{urlencode(active)}{suffix}")
        # when the filterset is created
        filterset = PostFilterset(querydict, queryset=post.blog.unfiltered_published_posts)
        # then no post matches, but the form still carries each active facet
        assert not filterset.qs.exists()
        for name, value in active.items():
            soup = BeautifulSoup(str(filterset.form[name]), "html.parser")
            assert soup.select_one("a.selected").get_text() == f"{value} (0)"
            assert soup.select_one(f'input[type=hidden][name="{name}"]')["value"] == value
        # and the facet counts of the API do not change
        assert filterset.filters["tag_facets"].facet_counts == {}

    def test_invalid_active_facet_is_not_kept(self, post):
        querydict = QueryDict("", mutable=True)
        querydict["tag_facets"] = "not a slug"
        filterset = PostFilterset(querydict, queryset=post.blog.unfiltered_published_posts)
        assert "tag_facets" not in filterset.form.fields

    def test_tag_used_for_two_posts_should_be_counted_twice(self, post, another_post):
        """
        This didn't happen because `PostTag.annotate` created the wrong group
        by clause (post_tag_id instead of tag_id).
        """
        # given two posts with the same tag
        post.tags.add("tag")
        post.save()
        another_post.tags.add("tag")
        another_post.save()
        # when the facet counts are fetched
        queryset = post.blog.unfiltered_published_posts
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then the tag is counted twice
        tag_facets = filterset.filters["tag_facets"].facet_counts
        assert tag_facets["tag"] == ("tag", 2)

    def test_months_are_listed_like_in_the_search_window(self):
        counts = {datetime(2025, 12, 1): 1, datetime(2026, 2, 1): 3, datetime(2026, 1, 1): 2}
        assert DateFacetChoicesMixin.transform_facet_counts_to_choices(counts) == [
            ("2026-02", "2026-02 (3)"),
            ("2026-01", "2026-01 (2)"),
            ("2025-12", "2025-12 (1)"),
        ]

    def test_bound_field_choices_should_be_set_from_facet_counts(self, post):
        """
        If this test fails, we are in big trouble since there's a lot of magic
        necessary to make the facet counts appear in the choices.
        """
        # given a queryset with a tagged post
        post.tags.add("tag")
        post.save()
        queryset = post.blog.unfiltered_published_posts
        # when we create a filterset
        filterset = PostFilterset(QueryDict(), queryset=queryset)
        # then the tag appears in the choices of the bound field
        slugs = {slug for slug, display in filterset.form["tag_facets"].field.choices}
        assert "tag" in slugs

    def test_tag_facet_label_is_escaped_in_rendered_form(self, post):
        post.tags.add("safe-slug")
        post.save()
        tag = post.tags.first()
        assert tag is not None
        tag.name = f'<img src=x onerror="alert({post.pk})">'
        tag.save()
        filterset = PostFilterset(QueryDict(), queryset=post.blog.unfiltered_published_posts)

        html = str(filterset.form["tag_facets"])

        assert "<img" not in html
        assert 'onerror="' not in html
        assert f"&lt;img src=x onerror=&quot;alert({post.pk})&quot;&gt; (1)" in html

    def test_category_facet_label_is_escaped_in_rendered_form(self, post):
        category = PostCategory.objects.create(
            name=f'<img src=x onerror="alert({post.pk})">', slug=f"safe-category-{post.pk}"
        )
        post.categories.add(category)
        post.save()
        filterset = PostFilterset(QueryDict(), queryset=post.blog.unfiltered_published_posts)

        html = str(filterset.form["category_facets"])

        assert "<img" not in html
        assert 'onerror="' not in html
        assert f"&lt;img src=x onerror=&quot;alert({post.pk})&quot;&gt; (1)" in html

    def test_remove_filters_not_in_configured_filters(self, mocker):
        # given the configured_filters are an empty set
        mocker.patch("cast.filters.appsettings.CAST_FILTERSET_FACETS", return_value=[])
        # when the filterset is created
        filterset = PostFilterset(QueryDict("foo=bar"))
        # then all filters are removed
        assert filterset.filters == {}


@pytest.mark.parametrize("selected", [set(), {"2026-11"}])
def test_facet_links_preserve_query_lists(selected):
    widget = CountFacetWidget()
    widget.data = QueryDict(
        "extension=first&extension=&extension=last&tag_facets=a&tag_facets=b"
        "&page=2&page=3&date_facets=old&date_facets=older"
    )
    original = list(widget.data.lists())
    html = widget.render_option("date_facets", selected, "2026-11", "November")
    query = parse_qs(BeautifulSoup(html, "html.parser").a["href"][1:], keep_blank_values=True)
    assert query == {"extension": ["first", "", "last"], "tag_facets": ["a", "b"], "date_facets": ["2026-11"]}
    assert list(widget.data.lists()) == original


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value",
    [
        "a2026-11",
        "2026-11suffix",
        "2026-1",
        "２０２６-11",
        "2026-１１",
        " 2026-11",
        "2026-11\n",
        "0000-01",
        "10000-01",
        "2026-00",
        "2026-13",
    ],
)
def test_date_facet_refuses_noncanonical_form_values(value):
    data = QueryDict("", mutable=True)
    data["date_facets"] = value
    filterset = PostFilterset(data, queryset=Post.objects.none())
    assert not filterset.form.is_valid()
    assert "date_facets" in filterset.form.errors
    assert not filterset.qs.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["0001-01", "2026-11", "9999-12", ""])
def test_date_facet_accepts_canonical_form_values(value):
    filterset = PostFilterset(QueryDict(f"date_facets={value}"), queryset=Post.objects.none())
    assert filterset.form.is_valid()
