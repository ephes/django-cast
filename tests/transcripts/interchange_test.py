"""Transcript files of other hosts become the three files that django-cast stores."""

import json
import time

import pytest

from cast.transcripts import dote, parsing, podlove, webvtt
from cast.transcripts.interchange import Passage, read_transcript, write_artifacts

PASSAGES = [
    Passage(690, 3140, "Anna", "Hallo & <willkommen>."),
    Passage(3_600_000, 3_601_000, "", "Ohne Namen."),
]


def srt(*blocks: str) -> bytes:
    return "\n\n".join(blocks).encode()


def podcastindex(*segments: object) -> bytes:
    return json.dumps({"version": "1.0.0", "segments": segments}).encode()


def test_the_three_files_have_the_same_passages():
    artifacts = write_artifacts(PASSAGES)

    assert artifacts["vtt"].decode() == (
        "WEBVTT\n\n00:00:00.690 --> 00:00:03.140\n<v Anna>Hallo &amp; &lt;willkommen&gt;.\n\n"
        "01:00:00.000 --> 01:00:01.000\nOhne Namen.\n"
    )
    assert read_transcript(artifacts["vtt"]) == PASSAGES
    podlove_data = json.loads(artifacts["podlove"])
    assert podlove_data["transcripts"][0] == {
        "start": "00:00:00.690",
        "start_ms": 690,
        "end": "00:00:03.140",
        "end_ms": 3140,
        "speaker": "Anna",
        "voice": "Anna",
        "text": "Hallo & <willkommen>.",
    }
    dote_data = json.loads(artifacts["dote"])
    index = dote.convert_dote_to_podcastindex_transcript(dote_data)
    assert read_transcript(json.dumps(index).encode()) == PASSAGES
    assert read_transcript(artifacts["podlove"]) == PASSAGES
    # The editor finds a passage in every file by its start.
    texts = {690: "Neu"}
    assert podlove.set_texts(podlove_data, texts) == dote.set_texts(dote_data, texts) == 1
    assert webvtt.set_texts_in_content(artifacts["vtt"].decode(), texts, require_all=True)[1] == 1


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_webvtt_loses_its_markup(newline):
    content = newline.join(
        [
            "\ufeffWEBVTT - a title",
            "",
            "NOTE",
            "not said",
            "",
            "intro",
            "00:01.000 --> 00:02.500 align:start",
            "<v.loud Anna Alt>Hallo <i>du</i>,",
            "<00:00:02.000>&lt;Bert&gt;</v>",
            "",
            "00:03.000 --> 00:04.000",
            "– <v Bert>Ja</v> [Musik] <v>nein",
            "",
            "00:05.000 --> 00:06.000",
            "",
            "nine --> ten",
            "no time",
        ]
    )
    assert read_transcript(content.encode()) == [
        Passage(1000, 2500, "Anna Alt", "Hallo du, <Bert>"),
        Passage(3000, 4000, "", "–"),
        Passage(3001, 4000, "Bert", "Ja"),
        Passage(3002, 4000, "", "[Musik]"),
        Passage(3003, 4000, "", "nein"),
    ]


def test_subrip():
    content = srt("  1\n00:00:00,160 --> 00:00:01,120\nAnna: Eins,\nzwei", "2\n01:00:01,5 --> 01:00:02,5\n<b>Drei</b>")
    assert read_transcript(content) == [
        Passage(160, 1120, "", "Anna: Eins, zwei"),
        Passage(3_601_500, 3_602_500, "", "Drei"),
    ]


def test_podcastindex_with_sentences():
    content = podcastindex(
        {"speaker": "Bert", "startTime": "5.5", "body": "Zweiter Satz ohne Ende."},
        {"speaker": "An<n>a\n", "startTime": 0.5, "endTime": 2, "body": "Erster\nSatz mit  Ende."},
        {"speaker": 7, "startTime": 6, "endTime": 1, "body": "Ende vor dem\0 Anfang."},
        {"startTime": True, "body": "keine Zeit"},
        {"startTime": 9},
        "nothing",
    )
    assert read_transcript(content) == [
        Passage(500, 2000, "An n a", "Erster Satz mit Ende."),
        Passage(5500, 6000, "Bert", "Zweiter Satz ohne Ende."),
        Passage(6000, 8000, "", "Ende vor dem Anfang."),
    ]


def test_podlove_keeps_the_starts_that_editors_use():
    segments = [
        {"start": "00:00:05.500", "end": "00:00:06", "voice": " Bert ", "text": "  Zwei\nZeilen "},
        {"start": "99:00:00", "start_ms": 1001, "speaker": "Anna", "voice": "Bert", "text": "Ein"},
        {"start": "00:00:07", "speaker": 5, "text": "Ohne Ende"},
        {"start": "00:00:08", "text": " "},
        {"start": "irgendwann", "text": "Ohne Anfang"},
        {"start": "00:00:09", "text": None},
        "kein Objekt",
    ]
    assert read_transcript(json.dumps({"transcripts": segments}).encode()) == [
        Passage(1001, 5500, "Anna", "Ein"),
        Passage(5500, 6000, "Bert", "Zwei Zeilen"),
        Passage(7000, 9000, "", "Ohne Ende"),
    ]


def test_names_in_the_text_become_speakers():
    content = (
        b"WEBVTT\n\n00:01.000 --> 00:02.000\n<v Anna>Anna : Hallo Anna: ja\n\n"
        b"00:01.500 --> 00:02.000\n<v Anna>Annabel: ja\n\n"
        b"00:02.000 --> 00:03.000\nSpeaker 1: Hi\ndu\nspeaker 2: Ja\n\n00:03.000 --> 00:04.000\n<v "
        + b"a" * 257
        + b">Lang\n"
    )
    assert [(passage.speaker, passage.text) for passage in read_transcript(content)] == [
        ("Anna", "Hallo Anna: ja"),
        ("Anna", "Annabel: ja"),
        ("Speaker 1", "Hi du"),
        ("speaker 2", "Ja"),
        ("", "Lang"),
    ]


def test_a_generic_name_in_json_becomes_the_speaker():
    content = podcastindex({"startTime": 1, "endTime": 2, "body": "Speaker 1: Und wer bist du?"})
    assert read_transcript(content) == [Passage(1000, 2000, "Speaker 1", "Und wer bist du?")]


def test_too_many_passages_are_refused(monkeypatch):
    monkeypatch.setattr("cast.transcripts.interchange.MAX_PASSAGES", 2)
    read_transcript(b"WEBVTT\n\n00:01.000 --> 00:02.000\n<v A>a</v>\n\n00:02.000 --> 00:03.000\n<v B>b</v>")
    monkeypatch.setattr("cast.transcripts.interchange.MAX_PASSAGES", 1)
    with pytest.raises(parsing.TranscriptArtifactError, match="too many"):
        read_transcript(write_artifacts(PASSAGES)["vtt"])


def test_podcastindex_with_single_words():
    words = [
        ("Anna", 0, "Das"),
        ("Anna", 1, "ist"),
        ("Anna", 2, "es.\n"),
        ("Anna", 3, "Oder?"),
        ("Bert", 4, "Ja"),
        ("Bert", 9, "nach"),
        ("Bert", 10, "Pause"),
    ]
    content = podcastindex(
        *(
            {"speaker": name, "startTime": start, "endTime": start + 0.5, "body": word}
            for name, start, word in reversed(words)
        )
    )
    assert read_transcript(content) == [
        Passage(0, 2500, "Anna", "Das ist es."),
        Passage(3000, 3500, "Anna", "Oder?"),
        Passage(4000, 4500, "Bert", "Ja"),
        Passage(9000, 10500, "Bert", "nach Pause"),
    ]


def test_podcastindex_with_short_segments_keeps_the_names_in_the_text_and_the_last_word():
    content = podcastindex(
        {"startTime": 0, "body": "Speaker 1: Hi"},
        {"startTime": 1, "body": "Speaker 2: Ja"},
        {"startTime": 2, "body": "Speaker 2: nun"},
        {"startTime": 3, "body": "gut"},
        {"startTime": 8, "endTime": 8.5, "body": "Pause"},
        {"startTime": 9, "body": "Speaker 1: Sicher?"},
    )
    assert read_transcript(content) == [
        Passage(0, 1000, "Speaker 1", "Hi"),
        Passage(1000, 8000, "Speaker 2", "Ja nun gut"),
        Passage(8000, 8500, "", "Pause"),
        Passage(9000, 11000, "Speaker 1", "Sicher?"),
    ]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"WEBVTT\n",
        b"<html><p>Hello</p></html>",
        b"Hello, this is only text.",
        b"\xff\xfe",
        b"{",
        b'{"segments": 1}',
        b'{"transcripts": 1}',
        b'{"transcripts": []}',
        b'{"segments": [], "segments": []}',
        b'{"a":' * 100_000,
        b"WEBVTT\n\n99999:00:00.000 --> 99999:00:01.000\nlate",
        b"WEBVTT\n\n00:00.000 --> 00:01.000\n&#" + b"9" * 5000 + b";",
    ],
)
def test_a_file_without_text_and_times_is_refused(content):
    with pytest.raises(parsing.TranscriptArtifactError):
        read_transcript(content)


def test_too_large_files_are_refused(monkeypatch):
    size = len(write_artifacts(PASSAGES)["podlove"])
    monkeypatch.setattr(parsing, "MAX_STORED_TRANSCRIPT_JSON_BYTES", size - 1)
    with pytest.raises(parsing.TranscriptArtifactError, match="10 MiB"):
        write_artifacts(PASSAGES)
    with pytest.raises(parsing.TranscriptArtifactError, match="10 MiB"):
        read_transcript(b" " * size)


@pytest.mark.parametrize(
    "payload", ["<v" + ".a" * 300_000 + " ", "<" * 600_000, "<v" * 300_000, "<v a" * 200_000, "<v>" * 100_000 + "a"]
)
def test_hostile_markup_takes_no_time(payload):
    started = time.monotonic()
    read_transcript(b"WEBVTT\n\n00:00.000 --> 00:01.000\nx" + payload.encode())
    assert time.monotonic() - started < 10  # an exponential or quadratic pattern would take hours


def test_many_words_at_the_same_time_take_no_time():
    started = time.monotonic()
    passages = read_transcript(podcastindex(*[{"startTime": 1, "endTime": 1, "body": "a"}] * 100_000))
    assert time.monotonic() - started < 20
    assert max(len(passage.text) for passage in passages) <= 1001
