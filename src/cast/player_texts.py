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

CONTEXT = "audio player"


def pgettext(context: str, message: str) -> str:
    """Mark a message for the catalog and return the English text unchanged."""
    return message


CUSTOM_PLAYER_TEXTS = {
    "audioPlayer": pgettext("audio player", "Audio player"),
    "play": pgettext("audio player", "Play"),
    "pause": pgettext("audio player", "Pause"),
    "seek": pgettext("audio player", "Seek"),
    "durationUnknown": pgettext("audio player", "duration unknown"),
    "timeOfDuration": pgettext("audio player", "%(time)s of %(duration)s"),
    "oneHour": pgettext("audio player", "1 hour"),
    "hours": pgettext("audio player", "%(count)s hours"),
    "oneMinute": pgettext("audio player", "1 minute"),
    "minutes": pgettext("audio player", "%(count)s minutes"),
    "oneSecond": pgettext("audio player", "1 second"),
    "seconds": pgettext("audio player", "%(count)s seconds"),
    "loading": pgettext("audio player", "Loading…"),
    "playing": pgettext("audio player", "Playing"),
    "paused": pgettext("audio player", "Paused"),
    "playbackFailed": pgettext("audio player", "Playback failed. Try again."),
    "audioUnavailable": pgettext("audio player", "Audio unavailable."),
    "shareWithTime": pgettext("audio player", "Share with current time"),
    "share": pgettext("audio player", "Share"),
    "startAt": pgettext("audio player", "Start at"),
    "startTime": pgettext("audio player", "Start time (minutes:seconds)"),
    "invalidStartTime": pgettext("audio player", "Enter a valid start time."),
    "shareUrl": pgettext("audio player", "Share URL"),
    "copy": pgettext("audio player", "Copy"),
    "copied": pgettext("audio player", "Copied!"),
    "close": pgettext("audio player", "Close"),
    "keyboardShortcuts": pgettext("audio player", "Keyboard shortcuts"),
    "playPauseKeys": pgettext("audio player", "Space / K"),
    "playPause": pgettext("audio player", "play / pause"),
    "skip": pgettext("audio player", "skip 5 seconds"),
    "startEndKeys": pgettext("audio player", "Home / End"),
    "startEnd": pgettext("audio player", "start / end"),
    "chapters": pgettext("audio player", "Chapters"),
    "chapterCount": pgettext("audio player", "%(count)s chapters"),
    "transcript": pgettext("audio player", "Transcript"),
    "lineCount": pgettext("audio player", "%(count)s lines"),
    "searchTranscript": pgettext("audio player", "Search transcript"),
    "search": pgettext("audio player", "Search…"),
    "previousMatch": pgettext("audio player", "Previous match"),
    "nextMatch": pgettext("audio player", "Next match"),
    "oneMatch": pgettext("audio player", "1 match"),
    "matches": pgettext("audio player", "%(count)s matches"),
    "follow": pgettext("audio player", "Follow"),
    "keyboardLines": pgettext("audio player", "Keyboard-navigable cues"),
    "keyboardLinesHint": pgettext("audio player", "Make transcript lines keyboard-focusable with Tab"),
    "loadingTranscript": pgettext("audio player", "Loading transcript…"),
    "transcriptUnavailable": pgettext("audio player", "Transcript unavailable."),
    "noTranscript": pgettext("audio player", "No transcript available for this episode."),
}

PODLOVE_LOADER_TEXTS = {
    "load": pgettext("audio player", "Load player"),
    "loadLabel": pgettext("audio player", "Load audio player"),
    "loading": pgettext("audio player", "Loading player..."),
    "retry": pgettext("audio player", "Try again"),
    "loadError": pgettext("audio player", "Unable to load the audio player. Please try again."),
    "missingEmbed": pgettext(
        "audio player", "Unable to load the audio player because no Podlove embed script is configured."
    ),
}


def translated_texts_json(texts: Mapping[str, str]) -> str:
    """Return the texts that differ from English in the active language as JSON, or ``""``.

    This only looks texts up. Activating a language here, even for a moment, would
    leave it active for the rest of the thread on sites without ``LocaleMiddleware``.
    """
    translations = {key: translation.pgettext(CONTEXT, english) for key, english in texts.items()}
    translated = {key: text for key, text in translations.items() if text != texts[key]}
    return json.dumps(translated, ensure_ascii=False, separators=(",", ":")) if translated else ""
