"""Template tags for the custom audio player."""

from typing import Any

from django import template
from django.utils.html import json_script

from .. import appsettings
from ..player import build_player_payload
from ..player_texts import CUSTOM_PLAYER_TEXTS, PODLOVE_LOADER_TEXTS, translated_texts_json
from ..renditions import get_rendition_or_none

register = template.Library()


@register.simple_tag
def cast_audio_player_mode() -> str:
    """Return the configured audio player mode (``"podlove"`` or ``"custom"``)."""
    return appsettings.CAST_AUDIO_PLAYER


@register.simple_tag
def cast_player_texts() -> str:
    """Return the texts of the custom player for ``data-texts``, or ``""`` on an English page.

    For themes that create the ``<cast-audio-player>`` element themselves::

        {% cast_player_texts as player_texts %}
        <cast-audio-player ...{% if player_texts %} data-texts="{{ player_texts }}"{% endif %}>
    """
    return translated_texts_json(CUSTOM_PLAYER_TEXTS)


@register.simple_tag
def cast_podlove_loader_texts() -> str:
    """Return the texts of the ``<podlove-player>`` element for ``data-texts``, or ``""`` on an English page."""
    return translated_texts_json(PODLOVE_LOADER_TEXTS)


@register.inclusion_tag("cast/audio/_custom_player.html", takes_context=True)
def cast_custom_player(context: dict[str, Any], audio: Any, post: Any, transport_share: bool = True) -> dict[str, Any]:
    """Render the inlined JSON payload + the custom player elements for ``audio``.

    The id is computed here so it is correct (the naive
    ``payload|json_script:"..."|add:pk`` filter chain does not work — ``add``
    would apply to the rendered ``<script>`` output, not the id argument).

    ``transport_share=False`` suppresses the player's built-in in-transport share
    button (it renders ``data-share="none"``). A host that owns a page-level share
    UI uses this so only one share entry point is visible; the player's read-only
    ``getShareState()`` API stays available so the host UI can still read the
    current time.
    """
    request = context.get("request")
    payload = build_player_payload(audio, post=post, request=request)
    player_id = f"cast-player-{audio.pk}"
    payload_id = f"cast-player-data-{audio.pk}"
    return {
        "player_script": json_script(payload, payload_id),
        "player_id": player_id,
        "payload_id": payload_id,
        "player_texts": cast_player_texts(),
        "transport_share": transport_share,
        "compact_on_phones": appsettings.CAST_AUDIO_PLAYER_COMPACT_ON_PHONES,
    }


@register.simple_tag
def cast_facade_cover(page: Any, blog: Any) -> dict[str, Any] | None:
    """The cover on the start button of the Podlove player: that of the post, else that of its blog.

    A post in a list has a ``cover_image_url`` instead. A broken cover counts as none.
    """
    source = page if getattr(page, "cover_image", None) and not getattr(page, "cover_image_url", "") else blog
    image = getattr(source, "cover_image", None)
    rendition = get_rendition_or_none(image, "fill-400x400") if image else None
    return {"rendition": rendition, "alt": source.cover_alt_text} if rendition else None
