"""The feed settings a site can turn on: all episodes in every feed, only the text, and Apple's explicit values."""

from xml.etree import ElementTree

import pytest
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from wagtail.documents.models import Document
from wagtail.documents.rich_text import DocumentLinkHandler
from wagtail.rich_text.feature_registry import FeatureRegistry

from cast.feeds import PodcastFeed
from cast.models import Audio, Episode
from cast.wagtail_hooks import DocumentLinkHandlerWithCache, register_page_link
from cast.wagtail_panels import EpisodeFeedStatusPanel
from tests.factories import EpisodeFactory

pytestmark = pytest.mark.django_db

ITUNES = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
ATOM = {"atom": "http://www.w3.org/2005/Atom"}
MIME_TYPES = {"MP3 first": "audio/mpeg", "M4A second": "audio/mp4", "Opus third": "audio/opus"}


def feed(client, podcast, audio_format, kind="rss"):
    url = reverse(f"cast:podcast_feed_{kind}", kwargs={"slug": podcast.slug, "audio_format": audio_format})
    response = client.get(url)
    assert response.status_code == 200
    return ElementTree.fromstring(response.content)


def enclosures(root):
    return {item.findtext("title"): item.find("enclosure").attrib for item in root.iter("item")}


def guids(root):
    return {item.findtext("title"): [guid.text for guid in item.findall("guid")] for item in root.iter("item")}


@pytest.fixture
def add_episode(podcast, user, body, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path

    def add(title, *formats):
        audio = Audio(user=user, title=title)
        for number, audio_format in enumerate(formats, 1):
            getattr(audio, audio_format).save(f"{title}.{audio_format}", ContentFile(b"a" * number), save=False)
        audio.save(duration=False, cache_file_sizes=False)
        slug = title.lower().replace(" ", "-")
        return EpisodeFactory(owner=user, parent=podcast, title=title, slug=slug, podcast_audio=audio, body=body)

    return add


@pytest.fixture
def mixed_podcast(podcast, add_episode):
    add_episode("MP3 first", "mp3")
    add_episode("M4A second", "m4a")
    add_episode("Opus third", "opus")
    add_episode("Without a file")
    return podcast


def test_a_feed_lists_only_its_format_by_default(client, mixed_podcast, use_dummy_cache_backend):
    assert set(enclosures(feed(client, mixed_podcast, "mp3"))) == {"MP3 first"}
    assert set(enclosures(feed(client, mixed_podcast, "m4a"))) == {"M4A second"}


@pytest.mark.parametrize("audio_format", Audio.audio_formats)
def test_every_feed_can_list_all_episodes(client, mixed_podcast, settings, use_dummy_cache_backend, audio_format):
    settings.CAST_FEED_ALL_EPISODES = True
    found = enclosures(feed(client, mixed_podcast, audio_format))
    assert {title: enclosure["type"] for title, enclosure in found.items()} == MIME_TYPES
    for title, enclosure in found.items():
        assert enclosure["url"].startswith("http://testserver/")
        assert enclosure["url"].rsplit(".")[-1] == title.split()[0].lower()
        assert enclosure["length"] == "1"


def test_an_episode_without_audio_has_no_enclosure():
    assert PodcastFeed().enclosure_format(Episode()) == ""


def test_atom_feed_can_list_all_episodes(client, mixed_podcast, settings, use_dummy_cache_backend):
    settings.CAST_FEED_ALL_EPISODES = True
    root = feed(client, mixed_podcast, "mp3", kind="atom")
    links = root.findall("atom:entry/atom:link[@rel='enclosure']", ATOM)
    assert sorted(link.attrib["type"] for link in links) == sorted(MIME_TYPES.values())


def test_all_episodes_keep_guid_and_prefer_the_format_of_the_feed(
    client, podcast, add_episode, settings, use_dummy_cache_backend
):
    add_episode("Both", "mp3", "m4a")
    add_episode("Only MP3", "mp3")
    before = {audio_format: feed(client, podcast, audio_format) for audio_format in ("mp3", "m4a")}
    settings.CAST_FEED_ALL_EPISODES = True
    after = {audio_format: feed(client, podcast, audio_format) for audio_format in ("mp3", "m4a")}

    # The complete feed stays as it is, the other one only gets the missing episode.
    assert ElementTree.tostring(after["mp3"]) == ElementTree.tostring(before["mp3"])
    assert enclosures(before["m4a"]).items() < enclosures(after["m4a"]).items()
    assert guids(before["m4a"]).items() < guids(after["m4a"]).items()
    assert guids(after["m4a"]) == guids(after["mp3"])
    assert enclosures(after["mp3"])["Both"]["type"] == "audio/mpeg"
    assert enclosures(after["m4a"])["Both"]["type"] == "audio/mp4"
    assert [len(guid) for guid in guids(after["m4a"]).values()] == [1, 1]


def test_feed_page_names_the_mp3_feed_first_if_it_has_all_episodes(client, podcast, add_episode, settings):
    def formats():
        page = client.get(reverse("cast:feed_detail", kwargs={"slug": podcast.slug}))
        return [feed["format"] for feed in page.context["podcast_feeds"]]

    settings.CAST_FEED_ALL_EPISODES = True
    assert formats() == []
    add_episode("First", "m4a")
    add_episode("Second", "m4a")
    assert formats() == ["mp3", "m4a"]
    add_episode("Third", "mp3")
    assert formats() == ["mp3", "m4a"]
    settings.CAST_FEED_ALL_EPISODES = False
    assert formats() == ["m4a", "mp3"]


@pytest.mark.parametrize("all_episodes", [False, True])
@pytest.mark.parametrize("formats", [(), ("m4a",)])
def test_feed_check_knows_that_one_file_is_enough(add_episode, settings, rf, admin_user, all_episodes, formats):
    settings.CAST_FEED_ALL_EPISODES = all_episodes
    episode = add_episode("Checked", *formats)
    request = rf.get("/")
    request.user = admin_user
    form = type("Form", (), {"is_bound": False})()
    panel = EpisodeFeedStatusPanel().bind_to_model(type(episode))
    context = panel.get_bound_panel(instance=episode, request=request, form=form).get_context_data({})
    everything = ["MP3", "M4A", "OGA", "OPUS"]
    if not formats:
        assert (context["available_formats"], context["missing_formats"]) == ([], everything)
    elif all_episodes:
        assert (context["available_formats"], context["missing_formats"]) == (everything, [])
    else:
        assert (context["available_formats"], context["missing_formats"]) == (["M4A"], ["MP3", "OGA", "OPUS"])


@pytest.fixture
def written_episode(add_episode):
    episode = add_episode("The title", "mp3")
    episode.body = [
        ("overview", [("paragraph", "<p>What it is about.</p>")]),
        ("detail", [("paragraph", "<p>All the links.</p>")]),
    ]
    episode.save()
    return episode


@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
def test_shownotes_can_start_with_their_text(
    client, podcast, written_episode, settings, use_dummy_cache_backend, theme
):
    podcast.template_base_dir = theme
    podcast.save()
    before = feed(client, podcast, "mp3").findtext("channel/item/description")
    assert before.index("The title") < before.index(written_episode.owner.username.title())
    assert before.index("The title") < before.index("What it is about.")

    settings.CAST_FEED_BODY_ONLY = True
    root = feed(client, podcast, "mp3")
    description = root.findtext("channel/item/description")
    assert description.startswith("<p>What it is about.</p>")
    assert description.endswith("<p>All the links.</p>")
    assert "The title" not in description
    assert "comment" not in description
    assert root.findtext("channel/item/itunes:summary", namespaces=ITUNES) == description


def test_posts_in_blog_feeds_can_start_with_their_text(client, post, settings, use_dummy_cache_backend):
    settings.CAST_FEED_BODY_ONLY = True
    url = reverse("cast:latest_entries_feed", kwargs={"slug": post.blog.slug})
    description = ElementTree.fromstring(client.get(url).content).findtext("channel/item/description")
    assert description
    assert "<header>" not in description


@pytest.mark.parametrize("body_only", [False, True])
def test_links_in_shownotes_have_a_complete_address(
    client, podcast, add_episode, settings, use_dummy_cache_backend, body_only
):
    settings.CAST_FEED_BODY_ONLY = body_only
    document = Document.objects.create(title="Slides", file=ContentFile(b"slides", name="slides.txt"))
    links = (
        f'<p><a linktype="document" id="{document.pk}">Slides</a> <a href="/about/?a=1&amp;b=2">About</a> '
        '<a href="https://other.example/x">Other</a> <a href="#top">Top</a> <a linktype="document" id="0">Gone</a></p>'
    )

    def add(title):
        episode = add_episode(title, "mp3")
        episode.body = [("overview", [("paragraph", links)])]
        episode.save()

    def document_queries():
        with CaptureQueriesContext(connection) as queries:
            root = feed(client, podcast, "mp3")
        return root, len([query for query in queries if 'FROM "wagtaildocs_document"' in query["sql"]])

    add("One")
    _, for_one = document_queries()
    add("Two")
    add("Three")
    root, for_three = document_queries()

    assert for_three == for_one
    items = root.findall("channel/item")
    assert len(items) == 3
    for item in items:
        description = item.findtext("description")
        assert f'<a href="http://testserver{document.url}">Slides</a>' in description
        assert '<a href="http://testserver/about/?a=1&amp;b=2">About</a>' in description
        assert '<a href="https://other.example/x">Other</a> <a href="#top">Top</a> <a>Gone</a>' in description
        assert item.findtext("itunes:summary", namespaces=ITUNES) == description
    # a page keeps the short addresses
    assert f'href="{document.url}"' in client.get(podcast.get_children().first().get_url()).content.decode()


def test_a_document_handler_of_the_site_stays():
    class SiteHandler(DocumentLinkHandler):
        pass

    for handler, expected in ((DocumentLinkHandler, DocumentLinkHandlerWithCache), (SiteHandler, SiteHandler)):
        features = FeatureRegistry()
        features.register_link_type(handler)
        register_page_link(features)
        assert features.link_types["document"] is expected


@pytest.mark.parametrize(("explicit", "expected"), [(1, "true"), (2, "false"), (3, "false")])
def test_explicit_can_use_the_values_apple_names(
    client, podcast, written_episode, settings, use_dummy_cache_backend, explicit, expected
):
    settings.CAST_FEED_EXPLICIT_TRUE_FALSE = True
    for page in (podcast, written_episode):
        page.explicit = explicit
        page.save()
    root = feed(client, podcast, "mp3")
    assert root.findtext("channel/itunes:explicit", namespaces=ITUNES) == expected
    assert root.findtext("channel/item/itunes:explicit", namespaces=ITUNES) == expected
