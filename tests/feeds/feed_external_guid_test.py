"""Episodes moved from another podcast host keep the GUID podcast apps already know."""

import importlib
from datetime import timedelta
from xml.etree import ElementTree

import pytest
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from wagtail.actions.convert_alias import ConvertAliasPageAction
from wagtail.actions.create_alias import CreatePageAliasAction

from cast.models import Audio, Episode
from tests.factories import EpisodeFactory, PodcastFactory

ATOM = "{http://www.w3.org/2005/Atom}"
FOREIGN_GUIDS = [
    "https://old-host.example/?p=123&show=a%20b",
    "tag:soundcloud,2010:tracks/123456789",
    "Buzzsprout-1234567",
    "6A7ECB4D-D7A1-4450-BC58-18E49E3FF079",
    "https://old-host.example/" + "x" * 1000,
]

pytestmark = pytest.mark.django_db


@pytest.fixture
def all_formats(episode):
    audio = Audio(user=episode.owner, title="all formats", duration=timedelta(seconds=1))
    for audio_format in Audio.mime_lookup:
        getattr(audio, audio_format).save(f"synthetic.{audio_format}", ContentFile(b"synthetic"), save=False)
    audio.save(duration=False, cache_file_sizes=True)
    episode.podcast_audio = audio
    episode.save()
    return episode


def feed_root(client, route, **kwargs):
    response = client.get(reverse(f"cast:{route}", kwargs=kwargs))
    assert response.status_code == 200
    return ElementTree.fromstring(response.content)


def sibling(episode, **kwargs):
    return EpisodeFactory.build(
        owner=episode.owner, title="sibling", slug="sibling", podcast_audio=episode.podcast_audio, body=[], **kwargs
    )


@pytest.mark.parametrize("audio_format", list(Audio.mime_lookup))
@pytest.mark.parametrize("external_guid", FOREIGN_GUIDS)
def test_podcast_feeds_emit_external_guid_unchanged(
    client, all_formats, use_dummy_cache_backend, audio_format, external_guid
):
    all_formats.external_guid = external_guid
    all_formats.save()
    kwargs = {"slug": all_formats.podcast.slug, "audio_format": audio_format}

    guid = feed_root(client, "podcast_feed_rss", **kwargs).find("./channel/item/guid")
    assert (guid.text, guid.attrib) == (external_guid, {"isPermaLink": "false"})

    entry = feed_root(client, "podcast_feed_atom", **kwargs).find(f"{ATOM}entry")
    assert entry.find(f"{ATOM}id").text == external_guid
    guid = entry.find(f"{ATOM}guid")
    assert (guid.text, guid.attrib) == (external_guid, {"isPermaLink": "false"})


@pytest.mark.parametrize("audio_format", list(Audio.mime_lookup))
def test_podcast_feeds_without_external_guid_keep_their_identity(
    client, all_formats, use_dummy_cache_backend, audio_format
):
    kwargs = {"slug": all_formats.podcast.slug, "audio_format": audio_format}

    guid = feed_root(client, "podcast_feed_rss", **kwargs).find("./channel/item/guid")
    assert (guid.text, guid.attrib) == (str(all_formats.uuid), {"isPermaLink": "false"})

    entry = feed_root(client, "podcast_feed_atom", **kwargs).find(f"{ATOM}entry")
    assert entry.find(f"{ATOM}id").text == entry.find(f"{ATOM}link").attrib["href"]
    guid = entry.find(f"{ATOM}guid")
    assert (guid.text, guid.attrib) == (str(all_formats.uuid), {"isPermaLink": "false"})


def test_latest_entries_feeds_of_a_podcast_use_the_same_guid(client, episode, use_dummy_cache_backend):
    slug = episode.podcast.slug
    for external_guid in ("", "old-guid"):
        episode.external_guid = external_guid
        episode.save()
        expected = external_guid or str(episode.uuid)
        assert feed_root(client, "latest_entries_feed", slug=slug).findtext("./channel/item/guid") == expected
        assert feed_root(client, "latest_entries_atom_feed", slug=slug).findtext(f"{ATOM}entry/{ATOM}id") == expected


def test_external_guid_is_unique_within_a_podcast(episode, site):
    episode.external_guid = "old-guid"
    episode.save()
    episode.save()  # an episode does not collide with itself

    with pytest.raises(ValidationError) as error:
        episode.podcast.add_child(instance=sibling(episode, external_guid="old-guid"))
    assert list(error.value.message_dict) == ["external_guid"]

    other = PodcastFactory(owner=episode.owner, title="other", slug="other", parent=site.root_page)
    other.add_child(instance=sibling(episode, external_guid="old-guid"))
    episode.podcast.add_child(instance=sibling(episode))
    assert Episode.objects.filter(external_guid="old-guid").count() == 2


def test_external_guid_must_not_repeat_the_uuid_of_another_episode(episode):
    with pytest.raises(ValidationError, match="already has this GUID"):
        episode.podcast.add_child(instance=sibling(episode, external_guid=str(episode.uuid)))

    episode.external_guid = str(episode.uuid)  # its own UUID is no conflict
    episode.save()

    episode.external_guid = "old-guid"  # clearing this value later would bring the UUID back
    episode.save()
    with pytest.raises(ValidationError, match="already has this GUID"):
        episode.podcast.add_child(instance=sibling(episode, external_guid=str(episode.uuid)))


def test_scheduled_publication_rejects_a_guid_taken_in_the_meantime(episode):
    due = timezone.now() - timedelta(minutes=1)
    taker, later = sibling(episode), sibling(episode)
    later.slug = later.title = "later"
    for page in (taker, later):
        episode.podcast.add_child(instance=page)
    for page, guid in ((episode, "old-guid"), (later, "later-guid")):
        page.external_guid = guid
        page.go_live_at = timezone.now() + timedelta(days=1)
        page.save_revision(approved_go_live_at=due).save()
    taker.external_guid = "old-guid"
    taker.save()

    call_command("publish_scheduled")

    guids = dict(Episode.objects.values_list("pk", "external_guid"))
    assert guids == {episode.pk: "", taker.pk: "old-guid", later.pk: "later-guid"}


def test_parentless_episode_defers_the_guid_check():
    Episode(title="no parent yet", external_guid="old-guid").clean()


def test_copy_is_a_new_feed_item_and_alias_mirrors_its_source(episode):
    episode.external_guid = "old-guid"
    episode.save()
    episode.save_revision()

    copied = episode.copy(update_attrs={"slug": "copied", "title": "copied"})
    assert copied.external_guid == ""
    assert copied.uuid != episode.uuid
    latest = copied.get_latest_revision_as_object()
    assert (latest.external_guid, latest.uuid) == ("", copied.uuid)

    alias = CreatePageAliasAction(episode, parent=episode.podcast, update_slug="alias", user=None).execute(
        skip_permission_checks=True
    )
    assert alias.feed_guid == "old-guid"
    episode.save()  # the alias does not block its source


@pytest.mark.parametrize("external_guid", ["", "old-guid"])
def test_a_feed_lists_an_episode_and_its_alias_once(client, all_formats, use_dummy_cache_backend, external_guid):
    def links(url_name, **kwargs):
        return [link.text for link in feed_root(client, url_name, **kwargs).findall("./channel/item/link")]

    def alias(slug, parent):
        return all_formats.create_alias(parent=parent, update_slug=slug)

    all_formats.external_guid = external_guid
    all_formats.save()
    all_formats.save_revision().publish()
    podcast = all_formats.podcast
    guid = external_guid or str(all_formats.uuid)
    first, _second = alias("first", podcast), alias("second", podcast)
    slug = podcast.slug
    source = [all_formats.get_full_url()]
    assert links("podcast_feed_rss", slug=slug, audio_format="m4a") == source
    assert links("latest_entries_feed", slug=slug) == source

    # without its source, one alias stays with the GUID
    Episode.objects.filter(pk=all_formats.pk).update(live=False)
    root = feed_root(client, "podcast_feed_rss", slug=slug, audio_format="m4a")
    assert [element.text for element in root.iter("guid")] == [guid]

    other = PodcastFactory(parent=podcast.get_parent(), title="other", slug="other")
    Episode.objects.filter(pk=all_formats.pk).update(live=True)
    elsewhere = alias("elsewhere", other)
    assert links("podcast_feed_rss", slug="other", audio_format="m4a") == [elsewhere.get_full_url()]
    assert first.feed_guid == elsewhere.feed_guid == guid


@pytest.mark.parametrize("external_guid", ["", "old-guid"])
def test_a_feed_lists_an_episode_and_its_converted_alias_once(
    client, all_formats, use_dummy_cache_backend, external_guid
):
    all_formats.external_guid = external_guid
    all_formats.save()
    all_formats.save_revision().publish()
    podcast = all_formats.podcast
    alias = all_formats.create_alias(parent=podcast, update_slug="alias")
    ConvertAliasPageAction(alias).execute(skip_permission_checks=True)
    # Even as the newer entry of the feed, the converted alias does not replace its source.
    Episode.objects.filter(pk=alias.pk).update(visible_date=timezone.now() + timedelta(minutes=1))

    for url_name, kwargs in (("podcast_feed_rss", {"audio_format": "m4a"}), ("latest_entries_feed", {})):
        root = feed_root(client, url_name, slug=podcast.slug, **kwargs)
        assert [link.text for link in root.findall("./channel/item/link")] == [all_formats.get_full_url()]

    all_formats.delete()
    root = feed_root(client, "podcast_feed_rss", slug=podcast.slug, audio_format="m4a")
    assert [element.text for element in root.iter("guid")] == [external_guid or str(alias.uuid)]


def test_a_feed_keeps_episodes_that_only_share_a_guid(client, all_formats, use_dummy_cache_backend):
    podcast = all_formats.podcast
    # Until 0.2.71 the copy of an episode kept its UUID. Editors made new episodes from such copies.
    copied = all_formats.copy(to=podcast, update_attrs={"slug": "copied", "title": "Another episode"}, keep_live=True)
    Episode.objects.filter(pk=copied.pk).update(uuid=all_formats.uuid)
    alias = all_formats.create_alias(parent=podcast, update_slug="alias")
    ConvertAliasPageAction(alias).execute(skip_permission_checks=True)

    def slugs(url_name, **kwargs):
        links = feed_root(client, url_name, slug=podcast.slug, **kwargs).findall("./channel/item/link")
        return {link.text.rstrip("/").rpartition("/")[2] for link in links}

    assert slugs("podcast_feed_rss", audio_format="m4a") == {all_formats.slug, "copied"}
    assert slugs("latest_entries_feed") == {all_formats.slug, "copied"}

    # Another audio makes the converted alias an episode of its own.
    audio = Audio.objects.create(user=all_formats.podcast_audio.user, m4a=all_formats.podcast_audio.m4a.name)
    Episode.objects.filter(pk=alias.pk).update(podcast_audio=audio)
    assert slugs("podcast_feed_rss", audio_format="m4a") == {all_formats.slug, "copied", "alias"}
    assert slugs("latest_entries_feed") == {all_formats.slug, "copied", "alias"}


def test_migration_is_reversible_and_lets_earlier_releases_insert_rows():
    migration = importlib.import_module("cast.migrations.0103_episode_external_guid")
    (operation,) = migration.Migration.operations
    assert operation.reversible
    with connection.cursor() as cursor:
        columns = {
            column.name: column.default
            for column in connection.introspection.get_table_description(cursor, "cast_episode")
        }
    assert columns["external_guid"] is not None
