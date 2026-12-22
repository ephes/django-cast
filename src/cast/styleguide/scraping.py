"""Read media links and transcripts out of pages and player data fetched for the styleguide.

Pure functions: nothing here fetches or stores anything.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from math import isfinite
from typing import Any
from urllib.parse import urljoin


class _StyleguideTranscriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.segments: list[dict[str, str]] = []
        self._segment_depth = 0
        self._segment_tag: str | None = None
        self._in_time = False
        self._in_text = False
        self._current_time: str | None = None
        self._current_text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_name = tag.lower()
        attr_map = {key: value for key, value in attrs}
        classes = attr_map.get("class") or ""
        if tag_name in {"div", "section"} and "transcript-segment" in classes:
            self._segment_depth = 1
            self._segment_tag = tag_name
            self._current_time = None
            self._current_text_parts = []
            return
        if self._segment_depth > 0:
            if self._segment_tag and tag_name == self._segment_tag:
                self._segment_depth += 1
            elif tag_name == "time":
                self._in_time = True
            elif tag_name == "p" and "transcript-text" in classes:
                self._in_text = True

    def handle_endtag(self, tag: str) -> None:
        tag_name = tag.lower()
        if self._segment_depth == 0:
            return
        if self._segment_tag and tag_name == self._segment_tag:
            self._segment_depth -= 1
            if self._segment_depth == 0:
                text = " ".join(part for part in self._current_text_parts if part).strip()
                if text:
                    self.segments.append(
                        {
                            "start": self._current_time or "",
                            "end": "",
                            "speaker": "",
                            "voice": "",
                            "text": text,
                        }
                    )
                self._current_time = None
                self._current_text_parts = []
                self._segment_tag = None
            return
        if tag_name == "time":
            self._in_time = False
        if tag_name == "p":
            self._in_text = False

    def handle_data(self, data: str) -> None:
        if self._in_time:
            self._current_time = (self._current_time or "") + data.strip()
        if self._in_text:
            text = data.strip()
            if text:
                self._current_text_parts.append(text)


def extract_video_data(html: str, page_url: str) -> tuple[str | None, str | None]:
    video_match = re.search(r"<video[^>]*>.*?</video>", html, flags=re.S | re.I)
    scope = video_match.group(0) if video_match else html
    source_match = re.search(r"<source[^>]*src=[\"']([^\"']+)[\"']", scope, flags=re.I)
    if source_match is None:
        source_match = re.search(r"https?://[^\"'\s>]+\.mp4[^\"'\s>]*", html, flags=re.I)
    if source_match is None:
        video_url = None
    elif source_match.lastindex:
        video_url = urljoin(page_url, source_match.group(1))
    else:
        video_url = urljoin(page_url, source_match.group(0))
    poster_match = re.search(r"poster=[\"']([^\"']+)[\"']", scope, flags=re.I)
    poster_url = urljoin(page_url, poster_match.group(1)) if poster_match else None
    return video_url, poster_url


def extract_cover_image_url(html: str, page_url: str) -> str | None:
    meta_candidates = [
        ("property", "og:image"),
        ("name", "twitter:image"),
        ("property", "twitter:image"),
    ]
    for attr_name, attr_value in meta_candidates:
        attr_pattern = re.escape(attr_name)
        value_pattern = re.escape(attr_value)
        match = re.search(
            rf"<meta[^>]*{attr_pattern}=[\"']{value_pattern}[\"'][^>]*content=[\"']([^\"']+)[\"']",
            html,
            flags=re.I,
        )
        if match is None:
            match = re.search(
                rf"<meta[^>]*content=[\"']([^\"']+)[\"'][^>]*{attr_pattern}=[\"']{value_pattern}[\"']",
                html,
                flags=re.I,
            )
        if match:
            return urljoin(page_url, match.group(1))
    return None


def _is_styleguide_image_url(url: str) -> bool:
    allowed_exts = (".jpg", ".jpeg", ".png")
    if not any(ext in url.lower() for ext in allowed_exts):
        return False
    if "cloudfront.net/images/" in url or "cloudfront.net/original_images/" in url:
        return True
    return False


def extract_original_image_urls(html: str, page_url: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    for raw_url in re.findall(r"data-full=[\"']([^\"']+)[\"']", html, flags=re.I):
        full_url = urljoin(page_url, raw_url)
        if not _is_styleguide_image_url(full_url):
            continue
        if full_url in seen:
            continue
        seen.add(full_url)
        urls.append(full_url)

    for raw_url in re.findall(
        r"<a[^>]*class=[\"'][^\"']*cast-gallery-link[^\"']*[\"'][^>]*href=[\"']([^\"']+)[\"']",
        html,
        flags=re.I,
    ):
        full_url = urljoin(page_url, raw_url)
        if not _is_styleguide_image_url(full_url):
            continue
        if full_url in seen:
            continue
        seen.add(full_url)
        urls.append(full_url)

    for raw_url in re.findall(r"https?://[^\"\s>]+/original_images/[^\"\s>]+", html):
        if raw_url in seen:
            continue
        seen.add(raw_url)
        urls.append(raw_url)

    for raw_url in re.findall(r"//[^\"\s>]+/original_images/[^\"\s>]+", html):
        full_url = f"https:{raw_url}"
        if full_url in seen:
            continue
        seen.add(full_url)
        urls.append(full_url)

    for raw_url in re.findall(r"/original_images/[^\"\s>]+", html):
        full_url = urljoin(page_url, raw_url)
        if full_url in seen:
            continue
        seen.add(full_url)
        urls.append(full_url)

    filtered: list[str] = []
    for full_url in urls:
        if not _is_styleguide_image_url(full_url):
            continue
        filtered.append(full_url)
    return filtered


def extract_audio_url(html: str) -> str | None:
    match = re.search(r"name=\"twitter:player:stream\" content=\"([^\"]+)\"", html)
    if match:
        return match.group(1)
    match = re.search(r"https?://[^\"\s>]+\.m4a", html)
    if match:
        return match.group(0)
    return None


def extract_podlove_player_api_url(html: str, page_url: str) -> str | None:
    matches = re.findall(r"<podlove-player[^>]*data-url=[\"']([^\"']+)[\"']", html, flags=re.I)
    for match in matches:
        if "/api/audios/podlove/" in match:
            return urljoin(page_url, match)
    if matches:
        return urljoin(page_url, matches[0])
    return None


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate control member.")
        result[key] = value
    return result


def _validate_podlove_control(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Control root must be an object.")
    if "version" in data and type(data["version"]) is not int:
        raise ValueError("Control version must be an integer.")
    show = data.get("show", {})
    if not isinstance(show, dict) or ("poster" in show and not isinstance(show["poster"], str)):
        raise ValueError("Invalid show metadata.")
    transcripts = data.get("transcripts", [])
    if not isinstance(transcripts, list):
        raise ValueError("Transcripts must be a list.")
    for segment in transcripts:
        if not isinstance(segment, dict) or not all(isinstance(segment.get(k), str) for k in ("start", "text")):
            raise ValueError("Invalid transcript segment.")
        if any(k in segment and not isinstance(segment[k], str) for k in ("end", "speaker", "voice")):
            raise ValueError("Invalid transcript field.")
    return data


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("Non-finite control number.")
    return number


def _refuse_json_constant(value: str) -> Any:
    raise ValueError("Non-finite control number.")


def parse_podlove_control(content: bytes) -> dict[str, Any]:
    """Return the player data of a Podlove API response; raise for anything but the expected shape."""
    data = json.loads(
        content.decode("utf-8", "strict"),
        object_pairs_hook=_unique_json_object,
        parse_constant=_refuse_json_constant,
        parse_float=_finite_json_float,
    )
    return _validate_podlove_control(data)


def extract_transcript_data(html: str, *, max_segments: int) -> dict[str, Any] | None:
    parser = _StyleguideTranscriptParser()
    parser.feed(html)
    segments = parser.segments[:max_segments]
    if not segments:
        return None
    return {"version": 1, "transcripts": segments}
