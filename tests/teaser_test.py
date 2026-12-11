import json

import pytest

from cast.teaser import post_teaser
from tests.factories import PostFactory


@pytest.mark.django_db
def test_teaser_prefers_the_search_description(post):
    post.search_description = "  A short summary. "

    assert post_teaser(post) == "A short summary."


@pytest.mark.django_db
def test_teaser_is_the_plain_overview_text(blog):
    body = [
        {
            "type": "overview",
            "value": [
                {"type": "paragraph", "value": "<p>Tom &amp; Jerry</p><p>second <b>paragraph</b></p>"},
                {"type": "code", "value": {"language": "python", "source": "print('no')"}},
            ],
        },
        {"type": "detail", "value": [{"type": "paragraph", "value": "<p>hidden detail</p>"}]},
    ]
    post = PostFactory(owner=blog.owner, parent=blog, title="teaser", slug="teaser", body=json.dumps(body))

    assert post_teaser(post) == "Tom & Jerry second paragraph"


@pytest.mark.django_db
def test_blank_description_uses_word_boundaries_in_the_overview(blog):
    words = " ".join(f"word{i}" for i in range(55))
    markup = f"<p>Eins<br>Zwei<script>hidden()</script></p><ul><li>Pod<b>cast</b></li><li>Tom &amp; Jerry</li></ul><p>{words}</p>"
    body = [{"type": "overview", "value": [{"type": "paragraph", "value": markup}]}]
    post = PostFactory(parent=blog, title="Overview", search_description="  ", body=json.dumps(body))

    assert post_teaser(post) == "Eins Zwei Podcast Tom & Jerry " + " ".join(f"word{i}" for i in range(54)) + "…"


@pytest.mark.django_db
def test_overview_teaser_skips_markup_with_long_unclosed_tag_runs(blog, monkeypatch):
    from cast import teaser

    fed = []

    class Spy(teaser._TeaserText):
        def feed(self, data: str) -> None:
            fed.append(data)
            super().feed(data)

    monkeypatch.setattr(teaser, "_TeaserText", Spy)
    flood = "<a" * 600 + "x" * 1000
    paragraphs = [{"type": "paragraph", "value": f"<p>{flood}</p>"}, {"type": "paragraph", "value": "<p>Kept</p>"}]
    body = [{"type": "overview", "value": paragraphs}]
    post = PostFactory(parent=blog, title="Overview", search_description="", body=json.dumps(body))

    assert post_teaser(post) == "Kept"
    assert fed == ["<p>Kept</p>"]  # the flood never reaches HTMLParser


@pytest.mark.django_db
def test_search_element_separates_words(blog):
    body = [
        {"type": "overview", "value": [{"type": "paragraph", "value": "<div>Before<search>Find</search>After</div>"}]}
    ]
    post = PostFactory(parent=blog, title="Overview", search_description="", body=json.dumps(body))

    assert post_teaser(post) == "Before Find After"
