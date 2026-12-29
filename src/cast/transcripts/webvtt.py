"""Pure WebVTT transcript transforms."""

import html
import re
from collections.abc import Iterator, Mapping

from . import parsing, podlove

_PHYSICAL_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
TIMING_SEPARATOR = "-->"
VOICE_OPENING_RE = re.compile(r"<v(?P<classes>(?:\.[^\s>]+)*)(?:\s+(?P<label>[^>]*))?>")
VOICE_CLOSING_RE = re.compile(r"</v>")
VOICE_TAG_RE = re.compile(rf"(?P<opening>{VOICE_OPENING_RE.pattern})|(?P<closing>{VOICE_CLOSING_RE.pattern})")
GENERIC_SPEAKER_PREFIX_RE = re.compile(r"^(?P<label>Speaker\s+\d+)\s*:\s*(?P<text>.*)$", re.IGNORECASE)
CUE_TAG_RE = re.compile(r"<[^>]*>")
LABEL_ECHO_SEPARATOR_RE = re.compile(r"\s*:\s*")


def webvtt_timestamp_to_ms(value: object) -> int | None:
    """Parse a WebVTT ``HH:MM:SS.mmm`` or ``MM:SS.mmm`` timestamp into milliseconds."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:([0-9]{1,18}):)?([0-5][0-9]):([0-5][0-9])\.([0-9]{1,3})", value.strip())
    if match is None:
        return None
    hours, minutes, seconds, millis = match.groups()
    return ((int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)) * 1000) + int(millis.ljust(3, "0"))


# A WebVTT parser skips optional whitespace around ``-->`` and ends the end
# timestamp after its millisecond digits; anything after it is read as settings.
# Cue detection for sanitizing is deliberately at least as permissive as a
# player; correction keys additionally require the end timestamp to stop at
# whitespace or the line end, so ``00:02.0000``, ``00:02.00x`` or glued settings
# never select a destination.
_TIMESTAMP_PATTERN = r"(?:[0-9]+:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{1,3}"
TIMING_LINE_RE = re.compile(rf"(?P<start>{_TIMESTAMP_PATTERN})[ \t]*-->[ \t]*(?P<end>{_TIMESTAMP_PATTERN})")
KEYED_TIMING_LINE_RE = re.compile(rf"{TIMING_LINE_RE.pattern}(?=[ \t]|$)")


def is_cue_timing_line(line: str) -> bool:
    """Whether ``line`` may be accepted as cue timings by a player (sanitize its payload)."""
    return TIMING_LINE_RE.match(line.strip()) is not None


def timing_line_start_ms(line: str) -> int | None:
    """Return the cue start of a timing line whose timestamps are in the supported domain."""
    match = KEYED_TIMING_LINE_RE.match(line.strip())
    if match is None or webvtt_timestamp_to_ms(match["end"]) is None:
        return None
    return webvtt_timestamp_to_ms(match["start"])


def cue_lines(content: str) -> Iterator[tuple[str, int | None, bool]]:
    """Yield untouched lines, a cue start for timing lines, and payload membership.

    Follows the WebVTT block-collection algorithm: a line containing ``-->``
    introduces a cue when it is the first line of a block, or the second line
    after a first line without ``-->`` (so ``NOTE``/``STYLE``/``REGION`` or an
    identifier followed by a timing line is a cue). Any other ``-->`` line, and
    every ``-->`` line in the file header, ends the current block and is
    re-read as the first line of a new block. Blocks without such a timing
    line (header, comments, styles, regions, failed timing lines) remain opaque
    through the next blank line.
    """
    block_lines = 0
    seen_arrow = False
    in_cue = False
    in_header = False
    for index, match in enumerate(_PHYSICAL_LINE_RE.finditer(content)):
        line = match.group()
        body, _ending = split_line_ending(line)
        body = body.strip(" \t")
        start_ms = None
        payload = False
        if not body:
            block_lines = 0
            seen_arrow = in_cue = in_header = False
        elif index == 0 and re.match(r"^\ufeff?WEBVTT(?:[ \t]|$)", body):
            block_lines = 1
            in_header = True
        elif TIMING_SEPARATOR in line:
            if in_header or not (block_lines == 0 or (block_lines == 1 and not seen_arrow)):
                # The arrow line ends the current block and starts a new one.
                block_lines = 0
                in_header = False
            block_lines += 1
            seen_arrow = True
            start_ms = timing_line_start_ms(line)
            # A rendered cue whose start cannot be keyed (e.g. an hour field
            # beyond the supported range) still has a payload to sanitize.
            in_cue = start_ms is not None or is_cue_timing_line(line)
        else:
            block_lines += 1
            payload = in_cue
        yield line, start_ms, payload


def split_line_ending(line: str) -> tuple[str, str]:
    """Split ``line`` into its body and its CRLF, LF, or CR ending (empty when there is none)."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith(("\n", "\r")):
        return line[:-1], line[-1:]
    return line, ""


def match_generic_speaker_prefix(body: str) -> tuple[str, re.Match[str]] | None:
    """Match a ``Speaker N:`` prefix after optional leading whitespace.

    Returns the leading whitespace and the match against the rest of ``body``,
    or ``None``. Detection, renaming and sanitising all use this helper so they
    agree on which payload lines carry a generic speaker prefix.
    """
    rest = body.lstrip()
    match = GENERIC_SPEAKER_PREFIX_RE.match(rest)
    if match is None:
        return None
    return body[: len(body) - len(rest)], match


def match_echoed_voice_label(body: str) -> tuple[str, re.Match[str], str, str] | None:
    """Match a leading voice opening whose label is repeated as a ``Label:`` text prefix.

    ``<v Alice>Alice: text`` is the form a renamed ``Speaker N:`` prefix takes:
    the voice span carries the label for renaming and sanitising, the visible
    prefix keeps the name readable in players that do not show voice names.
    Returns the leading whitespace, the voice-opening match, the cleaned label
    and the cue text after the echoed prefix, or ``None``.
    """
    rest = body.lstrip()
    match = VOICE_OPENING_RE.match(rest)
    if match is None:
        return None
    label = parsing.clean_speaker_label(match.group("label"))
    after_opening = rest[match.end() :]
    if not label or not after_opening.startswith(label):
        return None
    separator = LABEL_ECHO_SEPARATOR_RE.match(after_opening, len(label))
    if separator is None:
        return None
    return body[: len(body) - len(rest)], match, label, after_opening[separator.end() :]


def get_speaker_labels(content: str) -> set[str]:
    labels: set[str] = set()
    for line, _start_ms, is_payload in cue_lines(content):
        stripped = line.strip()
        if not is_payload:
            continue
        for match in VOICE_OPENING_RE.finditer(line):
            label = parsing.clean_speaker_label(match.group("label"))
            if label:
                labels.add(label)
        generic_prefix = match_generic_speaker_prefix(stripped)
        if generic_prefix is not None:
            labels.add(parsing.clean_speaker_label(generic_prefix[1].group("label")))
    return labels


def clear_suggestions_from_content(content: str, start_milliseconds: set[int]) -> tuple[str, int, bool]:
    rewritten_lines: list[str] = []
    payload_lines: list[str] | None = None
    should_clear = False
    applied = 0
    changed = False

    def flush_payload() -> None:
        nonlocal applied, changed, payload_lines, should_clear
        if payload_lines is None:
            return
        lines = payload_lines
        if should_clear:
            lines, cue_changed, cue_applied = clear_cue_voice(lines)
            if cue_applied:
                applied += 1
            changed = changed or cue_changed
        rewritten_lines.extend(lines)
        payload_lines = None
        should_clear = False

    for line, start_ms, is_payload in cue_lines(content):
        if payload_lines is not None:
            if is_payload:
                payload_lines.append(line)
                continue
            # A blank line or an arrow line that starts a new block ends the payload.
            flush_payload()

        if start_ms is not None:
            should_clear = start_ms in start_milliseconds
            payload_lines = []
        rewritten_lines.append(line)

    flush_payload()
    return "".join(rewritten_lines), applied, changed


def clear_cue_voice(lines: list[str]) -> tuple[list[str], bool, bool]:
    if not lines:
        return lines, False, False
    rewritten_lines = []
    changed = False
    for line in lines:
        rewritten_line = replace_generic_speaker_prefix(line, None)
        rewritten_line = VOICE_OPENING_RE.sub("", replace_echoed_voice_label(rewritten_line, None))
        rewritten_line = VOICE_CLOSING_RE.sub("", rewritten_line)
        changed = changed or rewritten_line != line
        if not rewritten_line.strip():
            # A line that only held the speaker label is dropped: a blank line would end the cue.
            continue
        rewritten_lines.append(rewritten_line)
    return rewritten_lines, changed, True


def apply_suggestions_to_content(content: str, names_by_start_ms: Mapping[int, str]) -> tuple[str, int, bool]:
    rewritten_lines: list[str] = []
    payload_lines: list[str] | None = None
    current_name: str | None = None
    applied = 0
    changed = False

    def flush_payload() -> None:
        nonlocal applied, changed, current_name, payload_lines
        if payload_lines is None:
            return
        lines = payload_lines
        if current_name:
            lines, cue_changed, cue_applied = set_cue_voice(lines, current_name)
            if cue_applied:
                applied += 1
            changed = changed or cue_changed
        rewritten_lines.extend(lines)
        current_name = None
        payload_lines = None

    for line, start_ms, is_payload in cue_lines(content):
        if payload_lines is not None:
            if is_payload:
                payload_lines.append(line)
                continue
            # A blank line or an arrow line that starts a new block ends the payload.
            flush_payload()

        if start_ms is not None:
            current_name = names_by_start_ms.get(start_ms)
            payload_lines = []
        rewritten_lines.append(line)

    flush_payload()
    return "".join(rewritten_lines), applied, changed


def add_missing_voices(content: str, podlove_data: Mapping[str, object]) -> str:
    """Name the voices of a transcript whose speakers are only in its Podlove file, as Voxhelm writes it."""
    segments = podlove_data.get("transcripts")
    if not isinstance(segments, list) or get_speaker_labels(content):
        return content
    speakers: dict[int, str] = {}
    for segment in segments:
        start_ms = podlove.segment_start_ms(segment) if isinstance(segment, dict) else None
        if start_ms is not None:
            # Two voices that start at the same moment cannot be told apart in the cues.
            label = parsing.clean_speaker_label(segment.get("speaker"))
            speakers[start_ms] = label if speakers.get(start_ms, label) == label else ""
    return apply_suggestions_to_content(content, speakers)[0]


def set_cue_voice(lines: list[str], name: str) -> tuple[list[str], bool, bool]:
    rewritten_lines = []
    changed = False
    has_voice_opening = False
    first_line_prefixed = False
    for index, line in enumerate(lines):
        prefixed_line = replace_generic_speaker_prefix(line, name)
        if prefixed_line != line:
            rewritten_lines.append(prefixed_line)
            changed = True
            first_line_prefixed = first_line_prefixed or index == 0
            continue
        rewritten_line, line_changed, line_has_voice_opening = set_payload_line_voice(line, name)
        rewritten_lines.append(rewritten_line)
        changed = changed or line_changed
        has_voice_opening = has_voice_opening or line_has_voice_opening
    if has_voice_opening or first_line_prefixed:
        return rewritten_lines, changed, True
    if not rewritten_lines:
        return rewritten_lines, False, False
    rewritten_lines[0] = f"{voice_opening(name)}{rewritten_lines[0]}"
    return rewritten_lines, True, True


def replace_echoed_voice_label(line: str, name: str | None) -> str:
    """Replace the echoed ``Label:`` of a ``<v Label>Label: text`` line with ``name``, or drop it for ``None``.

    The voice opening itself is left unchanged; callers rewrite or remove it.
    Lines without an echoed label are returned unchanged.
    """
    body, newline = split_line_ending(line)
    echoed_label = match_echoed_voice_label(body)
    if echoed_label is None:
        return line
    leading, match, _label, text = echoed_label
    echo = f"{name}: " if name is not None else ""
    return f"{leading}{match.group(0)}{echo}{text}{newline}"


def replace_generic_speaker_prefix(line: str, name: str | None) -> str:
    """Turn a leading ``Speaker N: text`` into ``<v Name>Name: text</v>``, or into ``text`` for ``None``.

    This treats a generic prefix in the suggestion path like a rename, so the
    old ``Speaker N:`` never stays visible next to an applied name and
    clearing a suggestion removes it like the voice label. Voice openings
    inside the text are set to ``name`` or dropped. Lines without a generic
    prefix are returned unchanged.
    """
    body, newline = split_line_ending(line)
    generic_prefix = match_generic_speaker_prefix(body)
    if generic_prefix is None:
        return line
    leading, match = generic_prefix
    text = match.group("text")
    if name is None:
        return f"{leading}{text}{newline}"
    text = VOICE_OPENING_RE.sub(lambda _match: voice_opening(name), text)
    return f"{leading}{voice_opening(name)}{name}: {text}</v>{newline}"


def set_payload_line_voice(line: str, name: str) -> tuple[str, bool, bool]:
    line_with_echo = replace_echoed_voice_label(line, name)
    rewritten_line, replacements = VOICE_OPENING_RE.subn(
        lambda _match: voice_opening(name),
        line_with_echo,
    )
    return rewritten_line, rewritten_line != line, replacements > 0


def rewrite_speakers(content: str, mapping: Mapping[str, str]) -> tuple[str, bool]:
    rewritten_lines = []
    changed = False
    for line, _start_ms, is_payload in cue_lines(content):
        if is_payload:
            line, line_changed = rewrite_payload_line(line, mapping)
            changed = changed or line_changed
        rewritten_lines.append(line)
    return "".join(rewritten_lines), changed


def rewrite_payload_line(line: str, mapping: Mapping[str, str]) -> tuple[str, bool]:
    """Rename ``<v label>`` voice openings and a leading ``Speaker N:`` prefix.

    A renamed voice opening keeps its classes. A renamed ``Speaker N:`` prefix
    becomes ``<v Name>Name: text</v>``: the voice span, closed on the same line
    so several prefixed lines in one cue do not nest, keeps the label
    detectable, renamable and sanitisable, and the echoed ``Name:`` keeps it
    visible in players that do not show voice names. Renaming such a line again
    replaces the echoed prefix together with the voice label instead of adding
    a second one. The line ending is kept.
    """
    body, newline = split_line_ending(line)

    def replace_voice_opening(match: re.Match[str]) -> str:
        label = parsing.clean_speaker_label(match.group("label"))
        target_label = mapping.get(label)
        if target_label is None:
            return match.group(0)
        return voice_opening(target_label, classes=match.group("classes"))

    generic_prefix = match_generic_speaker_prefix(body)
    echoed_label = match_echoed_voice_label(body)
    if generic_prefix is not None:
        leading, match = generic_prefix
        target_label = mapping.get(parsing.clean_speaker_label(match.group("label")))
        if target_label is not None:
            text = VOICE_OPENING_RE.sub(replace_voice_opening, match.group("text"))
            body = f"{leading}{voice_opening(target_label)}{target_label}: {text}</v>"
        else:
            body = VOICE_OPENING_RE.sub(replace_voice_opening, body)
    elif echoed_label is not None and echoed_label[2] in mapping:
        leading, match, label, text = echoed_label
        target_label = mapping[label]
        text = VOICE_OPENING_RE.sub(replace_voice_opening, text)
        body = f"{leading}{voice_opening(target_label, classes=match.group('classes'))}{target_label}: {text}"
    else:
        body = VOICE_OPENING_RE.sub(replace_voice_opening, body)

    rewritten_line = f"{body}{newline}"
    return rewritten_line, rewritten_line != line


def voice_opening(label: str, *, classes: str = "") -> str:
    return f"<v{classes} {label}>"


def escape_cue_text(text: str) -> str:
    """Escape one payload line, including the closing bracket of any literal arrow."""
    single_line = " ".join(text.split())
    return single_line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def set_cue_text(lines: list[str], text: str) -> list[str] | None:
    """Replace the text of one cue payload, keeping its voice tag and ``Speaker N:`` prefix.

    The payload becomes one line. Returns the lines unchanged when they already show
    ``text`` (ignoring markup), and ``None`` for a payload with other markup (several
    voices, styling tags) that would need a rewrite; such a cue is left alone.
    """
    if not lines:
        return None
    _body, ending = split_line_ending(lines[-1])
    body = " ".join(line.strip() for line in lines)
    prefix = suffix = ""
    voice_match = VOICE_OPENING_RE.match(body)
    if voice_match is not None:
        prefix = voice_match.group(0)
        if body.endswith("</v>"):
            suffix = "</v>"
    echoed_label = match_echoed_voice_label(body)
    if echoed_label is not None:
        # A renamed generic prefix repeats the voice name for native players.
        prefix = body[: len(body) - len(echoed_label[3])]
    else:
        # Older artifacts can still carry a generic prefix after the voice tag.
        generic_match = GENERIC_SPEAKER_PREFIX_RE.match(body[len(prefix) : len(body) - len(suffix)])
        if generic_match is not None:
            prefix += generic_match.string[: generic_match.start("text")]
    inner = body[len(prefix) : len(body) - len(suffix)]
    # A styled cue that already shows ``text`` needs no rewrite, so it is not refused.
    if " ".join(html.unescape(CUE_TAG_RE.sub("", inner)).split()) == " ".join(text.split()):
        return lines
    if CUE_TAG_RE.search(inner):
        return None
    return [f"{prefix}{escape_cue_text(text)}{suffix}{ending}"]


def set_texts_in_content(
    content: str, texts_by_start_ms: Mapping[int, str], *, require_all: bool = False
) -> tuple[str, int]:
    """Set cue text by start time, optionally requiring an editable cue for every start."""
    rewritten_lines: list[str] = []
    payload_lines: list[str] | None = None
    text: str | None = None
    changed = 0
    seen: set[int] = set()

    def flush_payload() -> None:
        nonlocal changed, payload_lines
        if payload_lines is None:
            return
        lines = payload_lines
        if text is not None:
            new_lines = set_cue_text(lines, text)
            if new_lines is None and require_all:
                raise ValueError("Cannot update this WebVTT passage: check its timestamps and formatting.")
            if new_lines is not None and new_lines != lines:
                lines = new_lines
                changed += 1
        rewritten_lines.extend(lines)
        payload_lines = None

    for line, start_ms, is_payload in cue_lines(content):
        if payload_lines is not None:
            if is_payload:
                payload_lines.append(line)
                continue
            # A blank line or an arrow line that starts a new block ends the payload.
            flush_payload()
        if start_ms is not None:
            text = texts_by_start_ms.get(start_ms)
            if text is not None:
                if start_ms in seen:
                    raise ValueError("Correction destination has ambiguous start times.")
                seen.add(start_ms)
            payload_lines = []
        rewritten_lines.append(line)

    flush_payload()
    if require_all and texts_by_start_ms.keys() - seen:
        raise ValueError("Correction destination has missing start times.")
    return "".join(rewritten_lines), changed


def apply_speaker_mapping_to_webvtt_content(content: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return content
    mapped_content, _changed = rewrite_speakers(content, mapping)
    return mapped_content


def sanitize_webvtt_content(content: str, allowed_speaker_labels: set[str] | None) -> str:
    if allowed_speaker_labels is None:
        return content

    sanitized_lines: list[str] = []
    # One entry per voice opening still open in the current cue: whether it was kept.
    open_voices: list[bool] = []
    for line, _start_ms, is_payload in cue_lines(content):
        if not is_payload:
            # Every timing line (keyed or not) and block boundary starts a fresh cue stack.
            open_voices = []
            if line == "\n" and sanitized_lines and sanitized_lines[-1].endswith("\r"):
                # Dropping an intervening line must not fuse CR and LF into one ending.
                line = "\r\n"
        else:
            line = _sanitize_webvtt_payload_line(line, allowed_speaker_labels, open_voices)
        if line:
            sanitized_lines.append(line)
    return "".join(sanitized_lines)


def _sanitize_webvtt_payload_line(line: str, allowed_speaker_labels: set[str], open_voices: list[bool]) -> str:
    """Drop hidden voice labels from one cue payload line.

    Voice tags are matched with a stack shared by the lines of one cue, so a
    hidden voice's ``</v>`` is removed with its opening even when voice spans
    nest (``<v Ann>Ann: x <v Zed>y</v></v>``) or an opening-only voice is
    closed on a later line. A closing tag with no opening in the cue is kept.
    """
    body, newline = split_line_ending(line)

    echoed_label = match_echoed_voice_label(body)
    if echoed_label is not None:
        leading, match, label, text = echoed_label
        if label not in allowed_speaker_labels:
            # Drop the visible ``Name:`` echo; the voice tags are removed below.
            body = f"{leading}{match.group(0)}{text}"

    def replace_voice_tag(match: re.Match[str]) -> str:
        if match.group("opening") is not None:
            label = parsing.clean_speaker_label(match.group("label"))
            kept = not label or label in allowed_speaker_labels
            open_voices.append(kept)
            return match.group(0) if kept else ""
        if not open_voices or open_voices.pop():
            return match.group(0)
        return ""

    body = VOICE_TAG_RE.sub(replace_voice_tag, body)

    generic_prefix = match_generic_speaker_prefix(body)
    if generic_prefix is not None:
        leading, match = generic_prefix
        label = parsing.clean_speaker_label(match.group("label"))
        if label and label not in allowed_speaker_labels:
            body = f"{leading}{match.group('text')}"

    # A blank payload record would end the cue before its remaining dialogue.
    return f"{body}{newline}" if body.strip(" \t") else ""
