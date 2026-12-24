"""The audio players show their texts in the language of the page."""

import json
import re
from html import unescape
from pathlib import Path

import pytest
from django.template import Context, Template
from django.template.loader import render_to_string
from django.utils import translation

from cast.player_texts import CUSTOM_PLAYER_TEXTS, PODLOVE_LOADER_TEXTS, translated_texts_json

SCRIPTS = Path(__file__).parents[1] / "javascript" / "src" / "audio"


@pytest.mark.parametrize(
    "script, texts", [("texts.ts", CUSTOM_PLAYER_TEXTS), ("podlove-player.ts", PODLOVE_LOADER_TEXTS)]
)
def test_scripts_and_catalog_have_the_same_english_texts(script, texts):
    source = (SCRIPTS / script).read_text(encoding="utf-8")
    block = source.split("const ENGLISH_TEXTS = {\n", 1)[1].split("\n};", 1)[0]
    in_script = dict(re.findall(r'^  (\w+): "(.*)",$', block, re.MULTILINE))
    assert in_script == texts


def texts_of(html: str) -> dict[str, str] | None:
    match = re.search(r'data-texts="([^"]*)"', html)
    return json.loads(unescape(match[1])) if match else None


@pytest.mark.django_db
def test_custom_player_gets_the_texts_of_the_page_language(audio, episode, rf_request):
    template = Template("{% load cast_audio_player %}{% cast_custom_player audio episode %}")
    context = {"audio": audio, "episode": episode, "request": rf_request}
    with translation.override("en-us"):
        english = template.render(Context(context))
    with translation.override("de-de"):
        german = template.render(Context(context))

    assert "data-texts" not in english
    texts = texts_of(german)
    assert texts is not None
    assert texts["transcript"] == "Transkript"
    assert texts["chapters"] == "Kapitel"
    assert texts.keys() == CUSTOM_PLAYER_TEXTS.keys()


@pytest.mark.django_db
def test_podlove_player_gets_the_texts_of_the_page_language(episode):
    context = {"page": episode, "value": episode.podcast_audio}
    with translation.override("en"):
        english = render_to_string("cast/audio/audio.html", context)
    with translation.override("de"):
        german = render_to_string("cast/audio/audio.html", context)

    assert "data-texts" not in english
    texts = texts_of(german)
    assert texts is not None
    assert texts["load"] == "Player laden"
    assert texts.keys() == PODLOVE_LOADER_TEXTS.keys()


def test_reading_the_texts_does_not_activate_a_language(settings):
    """Without ``LocaleMiddleware`` a page shows ``LANGUAGE_CODE`` as it is written."""
    settings.LANGUAGE_CODE = "de-DE"
    translation.deactivate()

    assert json.loads(translated_texts_json(CUSTOM_PLAYER_TEXTS))["chapters"] == "Kapitel"
    assert translation.get_language() == "de-DE"
