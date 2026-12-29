"""Read a transcript file, usually of another host, and write the three files that ``Transcript`` stores.

The files come from strangers, so no pattern here backtracks and there are limits. Only
times, speaker names and plain text get into the written files, no markup of cues.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Iterable, Iterator
from decimal import Decimal
from html import unescape
from itertools import islice
from typing import NamedTuple

from . import parsing, webvtt

SRT_COMMA_RE = re.compile(r"(\d\d:\d\d),(\d)", re.ASCII)
# Unlike the patterns in ``webvtt`` these cannot backtrack on hostile input.
_VOICE_RE = re.compile(r"<(?:/v|v(?:\.[^\s<>]*)?(?:\s([^<>]*))?)>")  # also the end of a voice, without a name
_TAG_RE = re.compile(r"<[^<>]*>")
_SENTENCE_END_RE = re.compile(r"[.!?…][\"'”’»)]*$")

MAX_START_MS = 999 * 3600 * 1000  # DOTe has three digits for the hours
MAX_PASSAGES = 100_000
MAX_VOICES = 1000  # in one cue
MAX_SPEAKER_LENGTH = 256  # what a speaker mapping stores
SHOWN_MS = 2000  # the last passage, if the file does not tell its end
WORDWISE = 2.5  # average number of words per segment, below which a file is meant for highlighting words
MAX_PAUSE_MS = 2000
MAX_JOINED_MS = 30_000
MAX_JOINED_CHARACTERS = 1000


class Passage(NamedTuple):
    """Something said without a break by one person, whose name is empty if the file does not tell it."""

    start_ms: int
    end_ms: int
    speaker: str
    text: str


def read_transcript(content: bytes) -> list[Passage]:
    """Read WebVTT, SubRip (SRT), PodcastIndex or Podlove JSON, whatever the content is.

    Raises ``TranscriptArtifactError`` if there is nothing with times in it.
    """
    if len(content) > parsing.MAX_STORED_TRANSCRIPT_JSON_BYTES:
        raise parsing.TranscriptArtifactError("The transcript exceeds 10 MiB.")
    content = content.removeprefix(b"\xef\xbb\xbf")
    if content.lstrip()[:1] == b"{":
        found: Iterable[Passage] = _read_json(content)
    else:
        try:
            found = _read_cues(content.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise parsing.TranscriptArtifactError("The transcript is not UTF-8.") from error
    passages = list(islice(found, MAX_PASSAGES + 1))
    if len(passages) > MAX_PASSAGES:
        raise parsing.TranscriptArtifactError("The transcript has too many passages.")
    if not (passages := _in_order(passages)):
        raise parsing.TranscriptArtifactError("The transcript has no text with times.")
    return passages


def write_artifacts(passages: Iterable[Passage]) -> dict[str, bytes]:
    """The content of the ``podlove``, ``vtt`` and ``dote`` files with the same passages."""
    segments, lines, cues = [], [], ["WEBVTT\n"]
    for start_ms, end_ms, speaker, text in passages:
        start, end = _timestamp(start_ms), _timestamp(end_ms)
        segments.append(
            {
                "start": start,
                "start_ms": start_ms,
                "end": end,
                "end_ms": end_ms,
                "speaker": speaker,
                "voice": speaker,
                "text": text,
            }
        )
        lines.append(
            {
                "startTime": start.replace(".", ","),
                "endTime": end.replace(".", ","),
                "speakerDesignation": speaker,
                "text": text,
            }
        )
        voice = webvtt.voice_opening(speaker) if speaker else ""
        cues.append(f"{start} --> {end}\n{voice}{webvtt.escape_cue_text(text)}\n")
    artifacts = {
        "podlove": json.dumps({"transcripts": segments}, ensure_ascii=False).encode(),
        "vtt": "\n".join(cues).encode(),
        "dote": json.dumps({"lines": lines}, ensure_ascii=False).encode(),
    }
    if max(map(len, artifacts.values())) > parsing.MAX_STORED_TRANSCRIPT_JSON_BYTES:
        raise parsing.TranscriptArtifactError("The transcript exceeds 10 MiB.")
    return artifacts


def _timestamp(milliseconds: int) -> str:
    seconds, milliseconds = divmod(milliseconds, 1000)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}.{milliseconds:03d}"


def _in_order(passages: Iterable[Passage]) -> list[Passage]:
    """Sorted, without empty ones, with an end, and with a start of its own, by which editors find a passage."""
    ordered: list[Passage] = []
    previous = -1
    for start_ms, end_ms, speaker, text in sorted(passages, key=lambda passage: passage.start_ms):
        # Characters that would end the voice tag, a line or a UTF-8 file do not belong into a name or a text.
        speaker = " ".join(_clean(re.sub(r"[<>]", " ", speaker)).split())
        text = " ".join(_clean(text).split())
        # A name in the text would stay visible where the site hides the speakers.
        if not speaker and (generic := webvtt.GENERIC_SPEAKER_PREFIX_RE.match(text)):
            speaker, text = generic["label"], generic["text"]
        elif speaker and text.startswith(speaker):
            if echo := webvtt.LABEL_ECHO_SEPARATOR_RE.match(text, len(speaker)):
                text = text[echo.end() :]
        speaker = speaker if len(speaker) <= MAX_SPEAKER_LENGTH else ""
        start_ms = max(start_ms, previous + 1)
        if text and start_ms <= MAX_START_MS:
            previous = start_ms
            ordered.append(Passage(start_ms, min(end_ms, MAX_START_MS + SHOWN_MS), speaker, text))
    for index, passage in enumerate(ordered):
        if passage.end_ms <= passage.start_ms:
            following = ordered[index + 1].start_ms if index + 1 < len(ordered) else passage.start_ms + SHOWN_MS
            ordered[index] = passage._replace(end_ms=following)
    return ordered


def _clean(text: str) -> str:
    return text.replace("\0", "").encode("utf-8", "ignore").decode()


def _read_cues(content: str) -> Iterator[Passage]:
    content = "\n".join(
        SRT_COMMA_RE.sub(r"\1.\2", line) if webvtt.TIMING_SEPARATOR in line else line for line in content.splitlines()
    )
    times: tuple[int, int] | None = None
    payload: list[str] = []
    for line, start_ms, is_payload in webvtt.cue_lines(content.strip("\n")):
        if is_payload:
            # The other way to name a speaker, for each line.
            payload.append(webvtt.GENERIC_SPEAKER_PREFIX_RE.sub(r"<v \g<label>>\g<text>", line.strip()))
            continue
        yield from _cue_passages(times, payload)
        times, payload = None, []
        timing = webvtt.TIMING_LINE_RE.match(line.strip())
        if start_ms is not None and timing is not None:
            times = start_ms, webvtt.webvtt_timestamp_to_ms(timing["end"]) or start_ms
    yield from _cue_passages(times, payload)


def _cue_passages(times: tuple[int, int] | None, payload: list[str]) -> Iterator[Passage]:
    """The cue as one passage, or one for each voice in it."""
    if times is None:
        return
    # A pattern with one group: text, then a name and the text after it for every voice.
    before, *voices = _VOICE_RE.split(" ".join(payload), maxsplit=MAX_VOICES)
    for speaker, text in [("", before), *zip(voices[::2], voices[1::2], strict=True)]:
        if not (text := _TAG_RE.sub("", text).strip()):
            continue
        try:
            yield Passage(*times, unescape(speaker or ""), unescape(text))
        except ValueError as error:  # a character reference with thousands of digits
            raise parsing.TranscriptArtifactError("The transcript has an invalid character.") from error


def _read_json(content: bytes) -> list[Passage]:
    try:
        data = parsing.load_json_artifact(io.BytesIO(content))
    except json.JSONDecodeError as error:
        raise parsing.TranscriptArtifactError("The transcript is no valid JSON.") from error
    return _read_podlove(data["transcripts"]) if "transcripts" in data else _read_podcastindex(data.get("segments"))


def _read_podlove(segments: object) -> list[Passage]:
    """The passages of the file for the player, with the starts by which editors find them there."""
    passages = []
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            continue
        start, end = (
            parsing.parse_record_decimal_seconds(segment, millisecond_field=f"{name}_ms", timestamp_fields=(name,))
            for name in ("start", "end")
        )
        if start is not None:
            speaker = parsing.clean_speaker_label(segment.get("speaker")) or parsing.clean_speaker_label(
                segment.get("voice")
            )
            start_ms, end_ms = _milliseconds(start), _milliseconds(start if end is None else end)
            passages.append(Passage(start_ms, end_ms, speaker, segment["text"]))
    return passages


def _read_podcastindex(segments: object) -> list[Passage]:
    passages = []
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict) or not isinstance(segment.get("body"), str):
            continue
        start = parsing.parse_timestamp_decimal_seconds(segment.get("startTime"))
        end = parsing.parse_timestamp_decimal_seconds(segment.get("endTime"))
        if start is not None:
            speaker = segment.get("speaker")
            start_ms, end_ms = _milliseconds(start), _milliseconds(start if end is None else end)
            passages.append(Passage(start_ms, end_ms, speaker if isinstance(speaker, str) else "", segment["body"]))
    words = sum(len(passage.text.split()) for passage in passages)
    return _join_words(passages) if words < WORDWISE * len(passages) else passages


def _milliseconds(seconds: Decimal) -> int:
    return int(seconds * 1000)


def _join_words(passages: list[Passage]) -> list[Passage]:
    """Make sentences of a file that has every word on its own."""
    words = sorted(passages, key=lambda passage: passage.start_ms)
    following_starts = [*(word.start_ms for word in words[1:]), words[-1].start_ms + SHOWN_MS]
    joined: list[Passage] = []
    label = ""  # the name in the text of the last passage, which stays there for ``_in_order``
    spoken_until = 0
    for word, following_start in zip(words, following_starts, strict=True):
        last = joined[-1] if joined else None
        text = word.text.strip()
        named = None if word.speaker else webvtt.GENERIC_SPEAKER_PREFIX_RE.match(text)
        # Without an end of its own, the last word would vanish the moment it is said.
        end_ms = word.end_ms if word.end_ms > word.start_ms else following_start
        if (
            last is not None
            and last.speaker == word.speaker
            and (named is None or named["label"] == label)
            and word.start_ms - spoken_until <= MAX_PAUSE_MS
            and word.end_ms - last.start_ms <= MAX_JOINED_MS
            and len(last.text) < MAX_JOINED_CHARACTERS
            and not _SENTENCE_END_RE.search(last.text[-5:])
        ):
            text = named["text"] if named else text
            joined[-1] = last._replace(end_ms=max(last.end_ms, end_ms), text=f"{last.text} {text}")
            spoken_until = max(spoken_until, word.end_ms)
        else:
            joined.append(word._replace(end_ms=end_ms, text=text))
            label = named["label"] if named else ""
            spoken_until = word.end_ms
    return joined
