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
