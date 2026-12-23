"""The German catalog ships compiled and translates what visitors see."""

import ast
import gettext
import re
from pathlib import Path

import pytest
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation

from cast.devdata import create_transcript
from cast.forms import AudioForm
from cast.models import Contributor, Episode, EpisodeContributor, HomePage

LOCALE_DIR = Path(__file__).parents[1] / "src" / "cast" / "locale"
GERMAN = LOCALE_DIR / "de" / "LC_MESSAGES"


def read_po_translations(path: Path, untranslated: set[str] | None = None) -> dict:
    """Return the translated, non-fuzzy entries of a .po file keyed like GNUTranslations._catalog."""
    entries: dict = {}
    current: dict = {}
    field = None
    fuzzy = False

    def flush() -> None:
        msgid = current.get("msgid")
        if not msgid:
            return
        if "msgctxt" in current:
            msgid = f"{current['msgctxt']}\x04{msgid}"
        if fuzzy:
            pass  # msgfmt leaves it out
        elif "msgid_plural" in current:
            forms = {int(key[7:-1]): value for key, value in current.items() if key.startswith("msgstr[")}
            if all(forms.values()):
                entries.update({(msgid, index): value for index, value in forms.items()})
        elif current.get("msgstr"):
            entries[msgid] = current["msgstr"]
        if untranslated is not None and msgid not in entries and (msgid, 0) not in entries:
            untranslated.add(msgid)

    for line in path.read_text(encoding="utf-8").splitlines() + [""]:
        if not line.strip():
            flush()
            current, field, fuzzy = {}, None, False
        elif line.startswith("#,"):
            fuzzy = fuzzy or "fuzzy" in line
        elif line.startswith("#"):
            continue
        elif line.startswith('"'):
            current[field] += ast.literal_eval(line)
        else:
            field, value = line.split(" ", 1)
            assert re.fullmatch(r"msgctxt|msgid|msgid_plural|msgstr(\[\d\])?", field), (
                f"unsupported .po field {field!r}"
            )
            current[field] = ast.literal_eval(value)
    return entries


def test_german_catalog_is_compiled_from_current_po():
    po = read_po_translations(GERMAN / "django.po")
    with (GERMAN / "django.mo").open("rb") as handle:
        compiled = gettext.GNUTranslations(handle)

    catalog = {key: value for key, value in compiled._catalog.items() if key}  # type: ignore[attr-defined]
    assert len(po) > 300
    assert catalog == po, "django.mo is stale: run `just messages` and commit the result"


def test_german_catalog_translates_visitor_strings():
    german = gettext.translation("django", localedir=LOCALE_DIR, languages=["de"])

    clean_label = german.gettext("clean")
    help_text = german.gettext("Choose clean to mark the content as clean in podcast feeds.")
    assert f"„{clean_label}“" in help_text
    assert german.gettext("Hosts and Guests") == "Hosts und Gäste"
    assert german.gettext("Back to episode") == "Zurück zur Episode"
    assert german.gettext("Transcript: %(title)s") == "Transkript: %(title)s"
    assert german.ngettext("Please correct the error below", "Please correct the errors below", 2) == (
        "Bitte korrigiere die folgenden Fehler"
    )


@pytest.mark.django_db
def test_german_request_renders_translated_theme_texts(client, episode):
    host = Contributor.objects.create(display_name="Catalog Host", slug="catalog-host")
    EpisodeContributor.objects.create(episode=episode, contributor=host, role=EpisodeContributor.ROLE_HOST)
    create_transcript(
        audio=episode.podcast_audio,
        podlove={"transcripts": [{"start": "00:00:00.620", "speaker": "Host", "text": "Ein Abschnitt."}]},
    )
    transcript_url = reverse(
        "cast:episode-transcript", kwargs={"blog_slug": episode.blog.slug, "episode_slug": episode.slug}
    )
    feed_detail_url = reverse("cast:feed_detail", kwargs={"slug": episode.blog.slug})

    with translation.override("de"):
        episode_page = client.get(episode.get_url(), {"theme": "plain"}).content.decode()
        transcript = client.get(transcript_url, {"theme": "plain"}).content.decode()
        feed_detail = client.get(feed_detail_url, {"theme": "plain"}).content.decode()

    assert "Hosts und Gäste" in episode_page
    assert "Hosts and Guests" not in episode_page
    assert "Transkript anzeigen" in episode_page
    assert f"<title>Transkript: {episode.title}</title>" in transcript
    assert "Zurück zur Episode" in transcript
    assert "Abonnieren" in feed_detail
    assert "Subscribe" not in feed_detail


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
def test_german_request_translates_blog_filters_and_html_lang(client, blog, theme):
    with translation.override("de"):
        content = client.get(blog.get_url(), {"theme": theme}).content.decode()

    assert '<html lang="de">' in content
    assert "Suche" in content
    assert "Zeiträume" in content
    assert "Date Facets" not in content
    assert "Datum (absteigend)" in content
    assert "Date (descending)" not in content


@pytest.mark.django_db
def test_german_facade_and_bootstrap4_error(episode):
    audio = episode.podcast_audio
    with translation.override("de"):
        facade = render_to_string(
            "cast/audio/audio.html", {"page": episode, "value": audio, "podlove_load_mode": "facade"}
        )
        error = render_to_string("cast/bootstrap4/404.html")
    assert "Folge abspielen" in facade
    assert f'aria-label="{audio.name} abspielen"' in facade
    assert "Seite nicht gefunden" in error
    assert '<meta name="robots" content="noindex, nofollow">' in error


def test_bootstrap4_default_gallery_uses_translated_controls():
    with translation.override("de"):
        gallery = render_to_string("cast/bootstrap4/gallery.html")
    assert ">Bildergalerie</h2>" in gallery
    assert 'aria-label="Schließen"' in gallery


# Visitors of German sites see these texts, so a translation would change those sites.
LEFT_IN_ENGLISH = {"Just HTML", "Select a theme for this site."}


def test_german_catalog_is_complete():
    untranslated: set[str] = set()
    read_po_translations(GERMAN / "django.po", untranslated)
    assert untranslated == LEFT_IN_ENGLISH


def test_german_editor_forms_have_german_labels():
    with translation.override("de"):
        episode_form = Episode.get_edit_handler().get_form_class()
        labels = {name: str(field.label) for name, field in episode_form.base_fields.items()}
        body = [str(block.label) for block in Episode.body.field.stream_block.child_blocks.values()]
        start_page = [str(block.label) for block in HomePage.body.field.stream_block.child_blocks.values()]
        audio_labels = {name: str(field.label) for name, field in AudioForm.base_fields.items()}

    assert labels["podcast_audio"] == "Podcast-Audio"
    assert labels["visible_date"] == "Datum"
    assert labels["body"] == "Inhalt"
    assert body == ["Übersicht", "Details"]
    assert start_page == ["Text", "Bild", "Galerie"]
    assert audio_labels["title"] == "Titel"
    assert audio_labels["chaptermarks"] == "Kapitelmarken"
