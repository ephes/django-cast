import pytest
from django.contrib.auth.models import AnonymousUser

from cast.models import NewsletterSettings, NewsletterSubscriber, TemplateBaseDirectory
from cast.newsletter import content
from cast.newsletter.content import _SiteRequest, html_to_mail_content
from cast.newsletter.mail import build_issue_mailing, newsletter_site_for
from tests.factories import PostFactory

POST_URL = "https://example.org/blog/post/"


def convert(html, **kwargs):
    return html_to_mail_content(html, base_url=POST_URL, **kwargs)


def test_wrappers_classes_and_page_header_are_dropped():
    result = convert(
        '<article class="post"><header><h1>Title</h1></header>\n  <section class="block"><section></section>\n'
        '<p data-block-key="x" class="y">One <b>two</b> <span class="z">three</span></p></section></article>'
    )

    assert result.html == "<div><div><p>One <b>two</b> three</p>\n</div>\n</div>\n"
    assert result.text == "One two three"
    assert not result.truncated


@pytest.mark.parametrize(
    "markup",
    [
        "<script>alert(1)</script>",
        "<style>p { color: red }</style>",
        '<div class="modal" aria-hidden="true"><div>modal</div><img src="/x.jpg"></div>',
        "<div hidden>secret</div>",
        '<img hidden src="/x.jpg">',
        '<video hidden src="/x.mp4"></video>',
        "<svg><path/><svg></svg>text</svg>",
        '<img src="data:image/gif;base64,R0lGOD" alt="">',
        "<img>",
        "<!-- comment -->",
    ],
)
def test_content_that_mail_clients_cannot_show_is_dropped(markup):
    result = convert(f"<p>before</p>{markup}<p>after</p>")

    assert result.html == "<p>before</p>\n<p>after</p>\n"
    assert result.text == "before\n\nafter"


def test_links_become_absolute_and_unsafe_ones_lose_their_target():
    result = convert(
        '<p><a href="/about/">About</a> <a href="#part">Part</a> <a href="mailto:me@example.org">me@example.org</a> '
        '<a href="https://example.com/">https://example.com/</a> <a href="javascript:alert(1)">Bad</a> '
        '<a href="http://[broken/">Broken</a> <a name="x">Anchor</a></p>'
    )

    assert '<a href="https://example.org/about/">About</a>' in result.html
    assert '<a href="https://example.org/blog/post/#part">Part</a>' in result.html
    assert "javascript" not in result.html
    assert "Bad Broken Anchor" in result.html
    assert result.text == (
        "About (https://example.org/about/) Part (https://example.org/blog/post/#part) me@example.org "
        "https://example.com/ Bad Broken Anchor"
    )


def test_picture_becomes_one_image_that_fits_the_mail():
    result = convert(
        '<a href="/full.jpg">\n<picture><source srcset="/a.avif 1110w" type="image/avif">'
        '<img class="cast-image" alt="A &amp; B" src="/a-1110.jpg" width="1110" height="740" loading="lazy" '
        'srcset="/a-1110.jpg 1110w, /a-2220.jpg 2220w, broken">\n</picture>\n</a>'
    )

    assert result.html == (
        '<a href="https://example.org/full.jpg"><img src="https://example.org/a-1110.jpg" alt="A &amp; B" width="600" '
        'style="max-width: 100%; height: auto; border: 0;"></a>'
    )
    assert result.text == "[A & B] (https://example.org/full.jpg)"


def test_image_without_srcset_keeps_its_size_and_missing_alt_text_is_named():
    result = convert('<img src="/a.jpg" width="80"><img src="/b.jpg">')

    assert 'src="https://example.org/a.jpg" alt="" width="80"' in result.html
    assert 'src="https://example.org/b.jpg" alt="" style=' in result.html
    assert result.text == "[Image][Image]"


def test_gallery_thumbnails_stand_side_by_side_and_are_listed_in_the_text():
    item = (
        '<li class="cast-gallery-item"><a href="/{0}-full.jpg"><img src="/{0}-120.jpg" width="120" alt="{0}" '
        'srcset="/{0}-120.jpg 120w, /{0}-360.jpg 360w"></a><figcaption>Caption {0}</figcaption></li>'
    )
    result = convert(f'<ul class="cast-gallery-list">{item.format("one")}{item.format("two")}</ul>')

    assert "<ul" not in result.html and "<li" not in result.html
    assert result.html.count("display: inline-block") == 2
    assert 'src="https://example.org/one-360.jpg" alt="one" width="180"' in result.html
    assert result.text == (
        "- [one] (https://example.org/one-full.jpg)\n  Caption one\n"
        "- [two] (https://example.org/two-full.jpg)\n  Caption two"
    )


def test_image_without_a_usable_file_leaves_its_alt_text():
    result = convert(
        '<a href="/full"><picture><source srcset="/a.avif"><img src="" srcset="" alt="A cat"></picture></a>'
    )

    assert result.html == '<a href="https://example.org/full">[A cat]</a>'
    assert result.text == "[A cat] (https://example.org/full)"


def test_link_around_blocks_keeps_its_address_in_the_text():
    result = convert(
        '<p>See</p><a href="/x/"><h2>Card</h2><p>Text</p>rest</a><a name="y"><p>Anchor</p></a>'
        '<a href="/z/"><p>Last</p></a>'
    )

    assert result.text == (
        "See\n\nCard\n\nText\n\nrest (https://example.org/x/)\n\nAnchor\n\nLast\n\n(https://example.org/z/)"
    )


def test_code_keeps_its_lines_without_highlighting_markup():
    result = convert(
        '<div class="highlight"><pre><span></span><code><span class="k">if</span> x &lt; 1:\n    <span>pass</span>\n'
        "</code></pre></div><p>Use <code>x</code>.</p>"
    )

    assert "<code>if x &lt; 1:\n    pass\n</code></pre>" in result.html
    assert "white-space: pre-wrap" in result.html
    assert '<code style="font-family: Consolas, Menlo, monospace;">x</code>' in result.html
    assert result.text == "if x < 1:\n    pass\n\nUse x."


def test_text_of_lists_quotes_rules_and_tables():
    result = convert(
        "<h1>Heading</h1><ul><li><p>One</p><div><p>more</p></div></li><li>Two<ol start='3'><li>a</li><li>b</li></ol>"
        "</li></ul><ol start='x'><li>first</li></ol><blockquote>said<br/>twice</blockquote><hr>"
        "<table><tr><td colspan='2'>1</td><td colspan='x'>2</td></tr><tr><th>3</th></tr></table><li>stray</li>"
    )

    assert '<h2 style="font-size: 1.25em;">Heading</h2>' in result.html
    assert '<ol start="3">' in result.html and "<ol><li>first</li>" in result.html
    assert '<td colspan="2">1</td><td>2</td>' in result.html
    assert result.text == (
        "Heading\n\n- One\n  more\n- Two\n  3. a\n  4. b\n\n1. first\n\n> said\n> twice\n\n* * *\n\n1 2\n3\n\nstray"
    )


def test_players_and_embeds_become_links_to_the_post():
    result = convert(
        '<p>Look:</p><video poster="/p.jpg"><source src="/v.mp4">no support</video><audio src="/a.mp3"></audio>'
        '<iframe src="https://video.example.com/embed/1"></iframe><p>Done</p>'
    )

    assert "/v.mp4" not in result.html and "/embed/" not in result.html and "no support" not in result.html
    assert result.html.count(f'<a href="{POST_URL}">') == 3
    assert result.text == (
        f"Look:\n\nWatch the video on the website ({POST_URL})\n\nListen to the audio on the website ({POST_URL})\n\n"
        f"Open the embedded content on the website ({POST_URL})\n\nDone"
    )


def test_a_video_that_is_still_converted_becomes_a_link_as_well():
    result = convert(
        '<figure class="cast-video-pending"><video poster="/p.jpg"></video><figcaption>Soon</figcaption></figure>'
        "<p>Done</p>"
    )

    assert "Soon" not in result.html
    assert result.text == f"Watch the video on the website ({POST_URL})\n\nDone"


def test_unbalanced_markup_is_closed():
    result = convert("<div><p>One <b>two</div></i><p>three")

    assert result.html == "<div><p>One <b>two</b></p>\n</div>\n<p>three</p>\n"
    assert result.text == "One two\n\nthree"


@pytest.mark.parametrize(
    "rest",
    ["<p>" + "x" * 100 + "</p>", "<br>" * 30, "<hr>" * 30, '<img src="/x.jpg">', "<video></video>", "<pre></pre>"],
)
def test_long_content_is_cut_in_both_versions(rest):
    result = convert(
        f"<div><p>First</p><ul><li>Second</li></ul>{rest}<script>x</script><p>Last</p></div>", max_bytes=60
    )

    assert result.truncated
    assert result.html.startswith("<div><p>First</p>\n<ul><li>Second</li>\n</ul>")
    assert result.html.endswith("</div>\n")
    assert len(result.html) < 120
    assert "Last" not in result.html and "Last" not in result.text
    assert result.text.startswith("First\n\n- Second")


@pytest.mark.parametrize("markup", ["<p>x</p>", "<div><ul><li><b>x</b></li></ul></div>", "<hr>", "<video></video>"])
def test_limit_covers_the_finished_html(markup):
    result = convert(markup * 1000, max_bytes=2000)

    assert result.truncated
    assert 1700 < len(result.html.encode()) <= 2000


@pytest.mark.django_db
def test_site_request_describes_an_anonymous_visit(site):
    site.port = 443
    request = _SiteRequest(site, "/blog/")

    assert isinstance(request.user, AnonymousUser)
    assert request.is_secure()
    assert request.build_absolute_uri("/x/") == "https://localhost/x/"


class TestFullPostMail:
    pytestmark = pytest.mark.django_db

    @pytest.fixture()
    def full(self, newsletter_settings):
        newsletter_settings.content = NewsletterSettings.Content.FULL
        newsletter_settings.reply_to = "replies@example.org"
        newsletter_settings.save()
        return newsletter_settings

    def mail(self, post):
        message = build_issue_mailing(newsletter_site_for(post.blog), post).message_for(
            NewsletterSubscriber(blog=post.blog, email="reader@example.org", token="secret-token")
        )
        [(html, _mimetype)] = message.alternatives
        return html, message.body

    def test_teaser_stays_the_default(self, newsletter_settings, post):
        assert newsletter_settings.content == NewsletterSettings.Content.TEASER

        for part in self.mail(post):
            assert "only_in_detail heading" not in part
            assert "Read in the browser" not in part
            assert "Read the post" in part

    @pytest.mark.parametrize("theme", ["plain", "bootstrap4", "does-not-exist"])
    def test_mail_contains_the_whole_post_in_every_theme(self, full, site, post, theme):
        TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": theme})

        html, text = self.mail(post)

        for part in (html, text):
            assert part.index("Read in the browser") < part.index("because you subscribed")
            assert part.index("because you subscribed") < part.index("in_all heading")
            assert part.index("in_all heading") < part.index("only_in_detail heading")
            assert part.index("only_in_detail heading") < part.index("Just reply to this mail")
            assert part.index("Just reply to this mail") < part.index("/cast/newsletter/unsubscribe/secret-token/")
            assert part.count("because you subscribed") == 1
            assert "Read the post" not in part
        assert html.count("<h1") == 1
        assert '<h2 style="font-size: 1.25em;">in_all heading</h2>' in html

    def test_reply_is_only_asked_for_with_a_reply_address(self, full, post):
        full.reply_to = ""
        full.save()

        assert all("reply" not in part for part in self.mail(post))

    def test_post_with_cover_image_gallery_and_missing_image(self, full, post_with_gallery, image):
        post_with_gallery.cover_image = image
        post_with_gallery.body.append(("detail", [("image", 987654)]))
        post_with_gallery.save()

        html, text = self.mail(post_with_gallery)

        assert '<img src="http://localhost/' in html
        for marker in ("<picture", "<source", "srcset", "<script", "class=", "data:"):
            assert marker not in html
        assert "[" in text

    def test_internal_links_are_absolute(self, full, blog, post):
        body = [("overview", [("paragraph", f'<p><a linktype="page" id="{post.pk}">other post</a></p>')])]
        linking = PostFactory(owner=blog.owner, parent=blog, title="linking", slug="linking", body="[]")
        linking.body = body
        linking.save()

        html, text = self.mail(linking)

        assert f'<a href="{post.full_url}">other post</a>' in html
        assert f"other post ({post.full_url})" in text

    def test_audio_and_episodes_link_to_the_website(self, full, post_with_audio, episode):
        for part in self.mail(post_with_audio):
            assert "This post contains audio" in part
        for part in self.mail(episode):
            assert "Listen to the episode" in part
            assert "This post contains audio" not in part

    def test_long_post_is_cut_and_links_to_the_rest(self, full, post, monkeypatch):
        monkeypatch.setattr(content, "MAX_CONTENT_BYTES", 100)

        for part in self.mail(post):
            assert "Read the rest in the browser" in part
            assert "only_in_detail heading" not in part
            assert "unsubscribe/secret-token" in part

    def test_german_mail(self, full, post_with_video):
        full.language = "de"
        full.save()

        html, text = self.mail(post_with_video)

        for part in (html, text):
            assert "Im Browser lesen" in part
            assert "Video auf der Website ansehen" in part
            assert "Newsletter abbestellen" in part
            assert "Klick" not in part
