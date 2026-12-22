"""Stored content that a rich-text write would lose must survive an author round trip."""

import json

import pytest
from bs4 import BeautifulSoup
from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse
from wagtail.documents import get_document_model

from cast.content.blocks import ConversionContext
from cast.content.convert import author_blocks_to_section, section_to_author_blocks
from cast.content.errors import ContentValidationError, ErrorCollector
from cast.content.markdown import markdown_to_author_blocks
from cast.content.richtext import fit_editor_structure
from cast.models import Post
from tests.factories import PostFactory

FEATURES = "bold italic h2 h3 h4 ol ul hr blockquote link document-link code".split()
EDITORS = {"default": {"WIDGET": "wagtail.admin.rich_text.DraftailRichTextArea", "OPTIONS": {"features": [*FEATURES]}}}

LOSSY_HTML = [
    '<p>Look <img src="/a.jpg" alt="x"/> here</p>',
    '<p>Look <img src="/a.jpg" alt="x"> here</p>',
    '<p>Look <a href="/big"><img src="/a.jpg" alt="x"/></a> here</p>',
    '<figure><img src="/a.jpg"/><figcaption>Caption</figcaption></figure>',
    '<p>Watch <iframe src="https://example.com/embed"></iframe> this</p>',
    '<p>Watch <video src="/a.mp4" controls></video> this</p>',
    '<p>Hear <audio src="/a.mp3" controls></audio> this</p>',
    "<table><tr><td>1</td><td>2</td></tr></table>",
    "<pre>one\n  two</pre>",
    "<blockquote><p>Words of others</p></blockquote>",
    "<ul><li><p>Item</p></li></ul>",
    "<p><u>Underlined</u></p>",
    "<h1>Title</h1>",
    '<h2 id="part">Part</h2><p><a href="#part">Up</a></p>',
    '<p><a name="part"></a>Part</p>',
    '<ol start="3"><li>Three</li></ol>',
    "<ol reversed><li>Two</li><li>One</li></ol>",
    '<ol><li value="7">Seven</li></ol>',
    '<ol type="A"><li>A</li></ol>',
    "<ol><li>One</li></ol><ol><li>One again</li></ol>",
    # Wagtail splits this list, and the second item gets number 1.
    "<ol><li>One<ul><li>Nested</li></ul></li><li>Two</li></ol>",
    "",
    " \n",
    '<p><a href="feed://example.com/feed">Feed</a></p>',
    '<p><a href="https://example.com">two<br/>lines</a></p>',
    "<li>Outside a list</li>",
]

EDITABLE_HTML = [
    "<h2>Heading</h2><p><b>bold</b> <i>italic</i> <code>code</code><br/>text &amp; more</p><hr/><p>End</p>",
    "<p>Some<strong> strong</strong><b>er</b> and <em>emphasised </em>words</p>",
    '<p><b><a href="https://example.com/?a=1&amp;b=2">Link</a></b> <a href="mailto:a@example.com">Mail</a></p>',
    '<p class="x" style="color: red">A <span class="y">styled</span> <a href="/a" target="_blank" rel="me">link</a></p>',
    "<ol><li>One<ol><li>Nested</li></ol></li><li>Two</li></ol>",
    "<ul><li>One<ol><li>Nested</li></ol></li><li>Two</li></ul>",
    "<ol><li>One</li></ol><p>Between</p><ol><li>One again</li></ol><ul><li>A</li></ul><ul><li>B</li></ul>",
    "<p>&lt;img&gt; and so<b></b> on</p>",
    "<blockquote>Quote<br/>second line</blockquote>",
    "<div>First</div>\n<div>Second</div>",
    "<p>a</p>\n\n<p></p><p>  b&nbsp; c <br/></p>",
    "<p>Rule<hr/>inside</p>",
    "bare text",
    '<p data-block-key="abc12">Commented</p>',
]


def context(section, **kwargs):
    return ConversionContext(section="overview", user=None, existing_section=section, **kwargs)


@pytest.fixture(autouse=True)
def editor_features(settings):
    settings.WAGTAILADMIN_RICH_TEXT_EDITORS = EDITORS


@pytest.mark.parametrize("identity", [{"id": "a"}, {}], ids=["with-id", "without-id"])
@pytest.mark.parametrize("html", LOSSY_HTML)
def test_content_a_write_would_lose_survives_a_round_trip(html, identity):
    stored = [{"type": "paragraph", "value": html, **identity}]

    author = section_to_author_blocks(stored, ctx=context(stored))

    assert author == [{"type": "unsupported", "value": {"stored_type": "paragraph", "position": "overview.0"}}]
    assert author_blocks_to_section(author, ctx=context(stored)) == stored


@pytest.mark.parametrize("html", EDITABLE_HTML)
def test_harmless_normalization_keeps_a_paragraph_editable(html):
    stored = [{"type": "paragraph", "value": html, "id": "a"}]

    author = section_to_author_blocks(stored, ctx=context(stored))

    assert author == [{"type": "paragraph", "value": html, "existing_block_id": "a"}]
    # What a write stores must stay editable, too.
    written = author_blocks_to_section(author, ctx=context(stored))
    assert section_to_author_blocks(written, ctx=context(written))[0]["type"] == "paragraph"


@pytest.mark.django_db
def test_internal_links_stay_editable_and_lose_nothing(blog):
    document = get_document_model().objects.create(title="Notes", file=ContentFile(b"Notes", name="notes.txt"))
    html = (
        f'<p><a linktype="page" id="{blog.pk}">Blog</a> <a id="{document.pk}" linktype="document">Notes</a> '
        '<a linktype="page" id="999999">Deleted</a></p>'
    )
    stored = [{"type": "paragraph", "value": html, "id": "a"}]

    author = section_to_author_blocks(stored, ctx=context(stored))
    assert author == [{"type": "paragraph", "value": html, "existing_block_id": "a"}]
    written = author_blocks_to_section(author, ctx=context(stored))[0]["value"]
    for reference in (f'linktype="page" id="{blog.pk}"', 'linktype="page" id="999999"'):
        assert reference in written
    assert f'linktype="document" id="{document.pk}"' in written or f'id="{document.pk}" linktype="document"' in written


@pytest.mark.django_db
def test_internal_links_are_preserved_when_the_editor_has_no_link_feature(settings, blog):
    settings.WAGTAILADMIN_RICH_TEXT_EDITORS = {
        "default": {"WIDGET": "wagtail.admin.rich_text.DraftailRichTextArea", "OPTIONS": {"features": ["bold"]}}
    }
    stored = [{"type": "paragraph", "value": f'<p><a linktype="page" id="{blog.pk}">Blog</a></p>', "id": "a"}]

    author = section_to_author_blocks(stored, ctx=context(stored))

    assert author[0]["type"] == "unsupported"
    assert author_blocks_to_section(author, ctx=context(stored)) == stored


@pytest.mark.parametrize("html", ['<p>a <img src="/a.jpg"/> b</p>', '<IMG SRC="/a.jpg">', "<img/>"])
def test_inline_images_are_rejected_on_write(html):
    with pytest.raises(ContentValidationError) as excinfo:
        author_blocks_to_section([{"type": "paragraph", "value": html}], ctx=context(None))
    assert excinfo.value.error_map == {
        "overview.0.value": [
            {"code": "inline_image", "message": "Use structured image blocks instead of inline images."}
        ]
    }


@override_settings(CAST_POST_BODY_BLOCKS={"overview": ["tests.custom_post_body_blocks.weeknote_links_block"]})
@pytest.mark.parametrize(
    "description",
    [
        '<p>Look <img src="/a.jpg"/> here</p>',
        '<embed embedtype="media" url="https://example.com/"/>',
        "<blockquote><p>Words of others</p></blockquote>",
    ],
)
def test_rich_text_in_custom_blocks_survives_a_round_trip(description):
    link = {"category": "a", "kind": "article", "title": "T", "url": "https://example.com/", "source": ""}
    link |= {"source_url": "", "description": description}
    stored = [{"type": "weeknote_links", "value": [{"type": "item", "value": link, "id": "i"}], "id": "a"}]

    author = section_to_author_blocks(stored, ctx=context(stored))

    assert author == [{"type": "unsupported", "value": {"stored_type": "weeknote_links", "position": "overview.0"}}]
    assert author_blocks_to_section(author, ctx=context(stored)) == stored
    link["description"] = "<p>Fine</p>"
    assert section_to_author_blocks(stored, ctx=context(stored))[0]["value"][0]["description"] == "<p>Fine</p>"


@pytest.mark.django_db
def test_patching_a_neighbor_keeps_a_paragraph_with_a_picture(api_client, blog, admin_user):
    picture = '<p>Look <img src="/a.jpg" alt="x"/> here</p>'
    stored = [{"type": "paragraph", "value": picture}, {"type": "paragraph", "value": "<p>Old</p>"}]
    post = PostFactory(
        parent=blog,
        owner=admin_user,
        title="Picture in the text",
        slug="picture-in-the-text",
        body=json.dumps([{"type": "overview", "value": stored}]),
    )
    post.save_revision(user=admin_user)
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_post_detail", kwargs={"pk": post.pk})
    original = api_client.get(url).json()

    overview = original["overview"]
    overview[1]["value"] = "<p>New</p>"
    response = api_client.patch(
        url, {"base_revision_id": original["latest_revision_id"], "overview": overview}, format="json"
    )

    assert response.status_code == 200, response.content
    values = [
        block["value"]
        for block in Post.objects.get(pk=post.pk).get_latest_revision_as_object().body.raw_data[0]["value"]
    ]
    assert values == [picture, "<p>New</p>"]


@pytest.mark.parametrize(
    "markdown, html",
    [
        ("> Words of others\n\nOwn words", "<blockquote>Words of others</blockquote><p>Own words</p>"),
        ("> one\n>\n> two *x*", "<blockquote>one<br/><br/>two <i>x</i></blockquote>"),
        ("- one\n\n- two", "<ul><li>one</li><li>two</li></ul>"),
        ("1. one\n\n   more\n\n2. two", "<ol><li>one<br/><br/>more</li><li>two</li></ol>"),
        ("- one\n- two\n  - sub", "<ul><li>one</li><li>two<ul><li>sub</li></ul></li></ul>"),
        ("- one\n\n  - sub\n\n- two", "<ul><li>one<ul><li>sub</li></ul></li><li>two</li></ul>"),
        # The editor puts the text of an item before its sublist.
        ("- one\n\n  - sub\n\n  more", "<ul><li>one<br/><br/>more<ul><li>sub</li></ul></li></ul>"),
        # It cannot hold these inside a quote. The text around them stays quoted and in order.
        ("> a\n>\n> - x\n>\n> b", "<blockquote>a</blockquote><ul><li>x</li></ul><blockquote>b</blockquote>"),
        ("> ## Title\n> text", "<h2>Title</h2><blockquote>text</blockquote>"),
        (
            "> a\n>\n> > inner\n>\n> b",
            "<blockquote>a</blockquote><blockquote>inner</blockquote><blockquote>b</blockquote>",
        ),
        ("> - x", "<ul><li>x</li></ul>"),
        ("- one\n\n  > two", "<ul><li>one</li></ul><blockquote>two</blockquote>"),
    ],
)
def test_markdown_quotes_and_lists_keep_their_form(markdown, html):
    errors = ErrorCollector()
    written = author_blocks_to_section(
        markdown_to_author_blocks(markdown, path="overview_markdown", errors=errors), ctx=context(None)
    )

    assert not errors
    assert [block["value"] for block in written] == [html]
    # Reading and sending back changes nothing.
    author = section_to_author_blocks(written, ctx=context(written))
    assert author == [{"type": "paragraph", "value": html, "existing_block_id": written[0]["id"]}]
    assert author_blocks_to_section(author, ctx=context(written)) == written


@pytest.mark.parametrize(
    "markdown, html",
    [
        ("> one\n>\n> > two\n>\n> three", "<p>one</p><p>two</p><p>three</p>"),
        ("- one\n\n  > two\n\n  three", "<ul><li>one two<br/><br/>three</li></ul>"),
        ("- > one\n  >\n  > > two", "<ul><li>one two</li></ul>"),
    ],
)
def test_markdown_quotes_keep_their_words_apart_when_the_editor_has_no_quotes(settings, markdown, html):
    settings.WAGTAILADMIN_RICH_TEXT_EDITORS = {}
    author = markdown_to_author_blocks(markdown, path="overview_markdown", errors=ErrorCollector())
    assert [block["value"] for block in author_blocks_to_section(author, ctx=context(None))] == [html]


@pytest.mark.parametrize(
    "html, fitted",
    [
        ("<li>one</li>", "<ul><li>one</li></ul>"),
        ("<ul><li>text<p>two</p>tail</li></ul>", "<ul><li>text<br/><br/>two<br/><br/>tail</li></ul>"),
        ("<ul><li>text<br/><p>two</p></li></ul>", "<ul><li>text<br/>two</li></ul>"),
        ("<blockquote><hr/></blockquote>", "<hr/>"),
        ("<blockquote></blockquote>", "<blockquote></blockquote>"),
        ('<blockquote><img src="/a.jpg"/><hr/></blockquote>', '<blockquote><img src="/a.jpg"/></blockquote><hr/>'),
    ],
)
def test_fit_editor_structure_accepts_html_of_other_sources(html, fitted):
    soup = BeautifulSoup(html, "html.parser")
    fit_editor_structure(soup)
    assert str(soup) == fitted
