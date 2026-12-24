"""Texts that the JavaScript of the audio players shows, translated by the catalog.

The scripts carry the English texts themselves. A page in another language hands
the translations over in a ``data-texts`` attribute; an English page has none.
The keys and the English texts are those of ``javascript/src/audio/texts.ts``
and ``javascript/src/audio/podlove-player.ts``.

All messages have the context "audio player": the catalogs of all apps are merged,
and a plain "Copy" or "Search…" would also replace the texts of Wagtail.
"""

import json
from collections.abc import Mapping

from django.utils import translation
from django.utils.functional import Promise
from django.utils.translation import pgettext_lazy

CUSTOM_PLAYER_TEXTS = {
    "audioPlayer": pgettext_lazy("audio player", "Audio player"),
    "play": pgettext_lazy("audio player", "Play"),
    "pause": pgettext_lazy("audio player", "Pause"),
    "seek": pgettext_lazy("audio player", "Seek"),
    "durationUnknown": pgettext_lazy("audio player", "duration unknown"),
    "timeOfDuration": pgettext_lazy("audio player", "%(time)s of %(duration)s"),
    "oneHour": pgettext_lazy("audio player", "1 hour"),
    "hours": pgettext_lazy("audio player", "%(count)s hours"),
    "oneMinute": pgettext_lazy("audio player", "1 minute"),
    "minutes": pgettext_lazy("audio player", "%(count)s minutes"),
    "oneSecond": pgettext_lazy("audio player", "1 second"),
    "seconds": pgettext_lazy("audio player", "%(count)s seconds"),
    "loading": pgettext_lazy("audio player", "Loading…"),
    "playing": pgettext_lazy("audio player", "Playing"),
    "paused": pgettext_lazy("audio player", "Paused"),
    "playbackFailed": pgettext_lazy("audio player", "Playback failed. Try again."),
    "audioUnavailable": pgettext_lazy("audio player", "Audio unavailable."),
    "shareWithTime": pgettext_lazy("audio player", "Share with current time"),
    "share": pgettext_lazy("audio player", "Share"),
    "startAt": pgettext_lazy("audio player", "Start at"),
    "startTime": pgettext_lazy("audio player", "Start time (minutes:seconds)"),
    "invalidStartTime": pgettext_lazy("audio player", "Enter a valid start time."),
    "shareUrl": pgettext_lazy("audio player", "Share URL"),
    "copy": pgettext_lazy("audio player", "Copy"),
    "copied": pgettext_lazy("audio player", "Copied!"),
    "close": pgettext_lazy("audio player", "Close"),
    "keyboardShortcuts": pgettext_lazy("audio player", "Keyboard shortcuts"),
    "playPauseKeys": pgettext_lazy("audio player", "Space / K"),
    "playPause": pgettext_lazy("audio player", "play / pause"),
    "skip": pgettext_lazy("audio player", "skip 5 seconds"),
    "startEndKeys": pgettext_lazy("audio player", "Home / End"),
    "startEnd": pgettext_lazy("audio player", "start / end"),
    "chapters": pgettext_lazy("audio player", "Chapters"),
    "chapterCount": pgettext_lazy("audio player", "%(count)s chapters"),
    "transcript": pgettext_lazy("audio player", "Transcript"),
    "lineCount": pgettext_lazy("audio player", "%(count)s lines"),
    "searchTranscript": pgettext_lazy("audio player", "Search transcript"),
    "search": pgettext_lazy("audio player", "Search…"),
    "previousMatch": pgettext_lazy("audio player", "Previous match"),
    "nextMatch": pgettext_lazy("audio player", "Next match"),
    "oneMatch": pgettext_lazy("audio player", "1 match"),
    "matches": pgettext_lazy("audio player", "%(count)s matches"),
    "follow": pgettext_lazy("audio player", "Follow"),
    "keyboardLines": pgettext_lazy("audio player", "Keyboard-navigable cues"),
    "keyboardLinesHint": pgettext_lazy("audio player", "Make transcript lines keyboard-focusable with Tab"),
    "loadingTranscript": pgettext_lazy("audio player", "Loading transcript…"),
    "transcriptUnavailable": pgettext_lazy("audio player", "Transcript unavailable."),
    "noTranscript": pgettext_lazy("audio player", "No transcript available for this episode."),
}

PODLOVE_LOADER_TEXTS = {
    "load": pgettext_lazy("audio player", "Load player"),
    "loadLabel": pgettext_lazy("audio player", "Load audio player"),
    "loading": pgettext_lazy("audio player", "Loading player..."),
    "retry": pgettext_lazy("audio player", "Try again"),
    "loadError": pgettext_lazy("audio player", "Unable to load the audio player. Please try again."),
    "missingEmbed": pgettext_lazy(
        "audio player", "Unable to load the audio player because no Podlove embed script is configured."
    ),
}


def translated_texts_json(texts: Mapping[str, Promise]) -> str:
    """Return the texts that differ from English in the active language as JSON, or ``""``."""
    with translation.override(None):
        english = {key: str(text) for key, text in texts.items()}
    translated = {key: str(text) for key, text in texts.items() if str(text) != english[key]}
    return json.dumps(translated, ensure_ascii=False, separators=(",", ":")) if translated else ""
