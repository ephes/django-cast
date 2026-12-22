"""Fetch demo images, audio and transcripts for the styleguide from configured sources.

One render shares an attempt and time budget; every fetched file gets its own
durable save transaction.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from io import BytesIO
from time import monotonic
from typing import Any, cast
from urllib.parse import urlparse
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image as PilImage
from wagtail.images.models import Image

from cast import appsettings
from cast.media_derivation import save_audio_with_derivations
from cast.models import (
    Audio,
)
from cast.safe_fetch import FetchError, FetchPolicy, fetch_bytes, validate_fetch_url

from . import scraping

STYLEGUIDE_USER_AGENT = "django-cast-styleguide/1.0"
STYLEGUIDE_REMOTE_BYTE_LIMITS = {
    "html": 2 * 1024**2,
    "control": 1024**2,
    "image": 20 * 1024**2,
    "audio": 100 * 1024**2,
}


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StyleguideRemoteMedia:
    gallery_images: list[Image] | None
    cover_image: Image | None
    audio: Audio | None
    transcript_data: dict[str, Any] | None
    video_url: str | None
    video_poster_url: str | None


def _styleguide_remote_media_enabled() -> bool:
    return bool(appsettings.CAST_STYLEGUIDE_REMOTE_MEDIA)


def _styleguide_setting_list(name: str) -> list[str]:
    value = getattr(appsettings, name)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item]
    if isinstance(value, str):
        return [value]
    return []


def _styleguide_image_source_urls() -> list[str]:
    return _styleguide_setting_list("CAST_STYLEGUIDE_IMAGE_SOURCE_URLS")


def _styleguide_podcast_source_url() -> str | None:
    url = appsettings.CAST_STYLEGUIDE_PODCAST_SOURCE_URL
    return str(url) if url else None


def _styleguide_transcript_source_url() -> str | None:
    url = appsettings.CAST_STYLEGUIDE_TRANSCRIPT_SOURCE_URL
    return str(url) if url else None


def _styleguide_video_source_url() -> str | None:
    url = appsettings.CAST_STYLEGUIDE_VIDEO_SOURCE_URL
    return str(url) if url else None


def _styleguide_remote_timeout() -> float:
    return float(appsettings.CAST_STYLEGUIDE_REMOTE_TIMEOUT)


def _styleguide_remote_image_limit() -> int:
    return int(appsettings.CAST_STYLEGUIDE_IMAGE_LIMIT)


def _styleguide_transcript_max_segments() -> int:
    return int(appsettings.CAST_STYLEGUIDE_TRANSCRIPT_MAX_SEGMENTS)


@dataclass
class _RemoteAttemptBudget:
    deadline: float = field(default_factory=lambda: monotonic() + 30)
    seen: set[str] = field(default_factory=set)
    html_pages: dict[str, str | None] = field(default_factory=dict)

    def admit(self, url: str) -> None:
        if url in self.seen or len(self.seen) >= 24 or monotonic() >= self.deadline:
            raise FetchError("Styleguide remote attempt envelope exhausted or URL already attempted.")
        self.seen.add(url)


_remote_budget: ContextVar[_RemoteAttemptBudget | None] = ContextVar("styleguide_remote_budget", default=None)


@contextmanager
def _remote_fetch_scope() -> Iterator[None]:
    if _remote_budget.get() is not None:
        yield
        return
    token = _remote_budget.set(_RemoteAttemptBudget())
    try:
        yield
    finally:
        _remote_budget.reset(token)


def _styleguide_fetch_policy(kind: str) -> FetchPolicy:
    sources = [
        *_styleguide_image_source_urls(),
        _styleguide_podcast_source_url(),
        _styleguide_transcript_source_url(),
        _styleguide_video_source_url(),
        *appsettings.CAST_STYLEGUIDE_REMOTE_ALLOWED_ORIGINS,
    ]
    origins = frozenset((urlparse(url).scheme.lower(), urlparse(url).netloc.lower()) for url in sources if url)
    return FetchPolicy(
        allowed_origins=origins,
        max_bytes=STYLEGUIDE_REMOTE_BYTE_LIMITS[kind],
        timeout=_styleguide_remote_timeout(),
        block_private_addresses=not appsettings.CAST_STYLEGUIDE_REMOTE_ALLOW_PRIVATE,
        require_complete_response=True,
    )


def _styleguide_fetch(url: str, kind: str) -> bytes:
    budget = _remote_budget.get()
    if budget is not None:
        budget.admit(url)
    return fetch_bytes(
        url,
        policy=_styleguide_fetch_policy(kind),
        headers={"User-Agent": STYLEGUIDE_USER_AGENT},
    )


def _fetch_remote_html(url: str) -> str | None:
    budget = _remote_budget.get()
    if budget is not None and url in budget.html_pages:
        # Gallery and video fallback read the same configured pages; reuse the
        # first outcome instead of refusing the repeated URL as a new attempt.
        return budget.html_pages[url]
    try:
        html: str | None = _styleguide_fetch(url, "html").decode("utf-8", "ignore")
    except Exception:
        html = None
    if budget is not None:
        budget.html_pages[url] = html
    return html


class _PodloveControlRefused(Exception):
    """Fetched Podlove control data failed admission."""


def _fetch_podlove_data(url: str) -> dict[str, Any] | None:
    """Return ``None`` when control data is unavailable; raise when it is invalid."""
    try:
        content = _styleguide_fetch(url, "control")
    except Exception:
        return None
    try:
        return scraping.parse_podlove_control(content)
    except Exception as exc:
        raise _PodloveControlRefused from exc


@contextmanager
def _remote_file_save(model: Any, field_name: str, filename: str, content: bytes) -> Iterator[None]:
    """Own a fresh storage name through persistence and postcommit failures."""
    field = getattr(model, field_name)
    name = None
    try:
        # Refuse ambient application transactions before creating a file: cleanup
        # needs to inspect committed row references after the owning rollback.
        with transaction.atomic(durable=True):
            field.save(f"{uuid4().hex}-{filename}", ContentFile(content), save=False)
            name = field.name
            yield
    except Exception:
        if name:
            try:
                if not type(model).objects.filter(**{field_name: name}).exists():
                    field.storage.delete(name)
            except Exception:
                logger.warning("Could not compensate a remote styleguide file.", exc_info=True)
        raise


def _get_or_create_remote_image(url: str, user: User) -> Image | None:
    title = f"Styleguide source: {url}"
    existing = Image.objects.filter(title=title).first()
    if existing is not None:
        return existing
    try:
        content = _styleguide_fetch(url, "image")
    except Exception:
        return None
    try:
        with PilImage.open(BytesIO(content)) as pil_image:
            width, height = pil_image.size
    except Exception:
        return None
    filename = urlparse(url).path.rsplit("/", 1)[-1] or "styleguide-image.jpg"
    image = Image(title=title)
    with _remote_file_save(image, "file", filename, content):
        image.width = width
        image.height = height
        image.save()
    return image


def _backfill_legacy_styleguide_audio_titles(user: User) -> None:
    """Migrate legacy 'Styleguide source: <url>' titles to clean display titles."""
    prefix = "Styleguide source: "
    for audio in Audio.objects.filter(user=user, title__startswith=prefix):
        source_url = cast(str, audio.title).removeprefix(prefix)
        # Only migrate titles where the suffix looks like a URL
        if not source_url.startswith(("http://", "https://")):
            continue
        fn = urlparse(source_url).path.rsplit("/", 1)[-1] or "audio"
        stem = fn.rsplit(".", 1)[0] if "." in fn else fn
        audio.title = f"Podcast Episode ({stem})"
        audio.data["styleguide_source_url"] = source_url
        audio.save()


def _get_or_create_remote_audio(url: str, user: User) -> Audio | None:
    _backfill_legacy_styleguide_audio_titles(user)
    filename = urlparse(url).path.rsplit("/", 1)[-1] or "styleguide-audio.m4a"
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    clean_title = f"Podcast Episode ({stem})"
    # Primary dedup: by URL stored in data, scoped to user
    existing = Audio.objects.filter(user=user, data__styleguide_source_url=url).first()
    if existing is not None:
        if existing.title != clean_title:
            existing.title = clean_title
            existing.save()
        return existing
    # Fallback: transitional row with clean title but no URL in data (from prior patch)
    transitional = (
        Audio.objects.filter(user=user, title=clean_title).exclude(data__has_key="styleguide_source_url").first()
    )
    if transitional is not None:
        transitional.data["styleguide_source_url"] = url
        transitional.save()
        return transitional
    try:
        content = _styleguide_fetch(url, "audio")
    except Exception:
        return None
    audio = Audio(user=user, title=clean_title, data={"styleguide_source_url": url})
    with _remote_file_save(audio, "m4a", filename, content):
        save_audio_with_derivations(audio)
    return audio


def _empty_styleguide_remote_media() -> StyleguideRemoteMedia:
    return StyleguideRemoteMedia(
        gallery_images=None,
        cover_image=None,
        audio=None,
        transcript_data=None,
        video_url=None,
        video_poster_url=None,
    )


def _styleguide_remote_html_pages(urls: list[str]) -> list[tuple[str, str]]:
    pages: list[tuple[str, str]] = []
    for page_url in urls[:24]:
        if not page_url:
            continue
        html = _fetch_remote_html(page_url)
        if html is None:
            continue
        pages.append((page_url, html))
    return pages


@_remote_fetch_scope()
def _fetch_styleguide_remote_gallery_images(user: User) -> list[Image] | None:
    gallery_images: list[Image] = []
    image_urls: list[str] = []
    for page_url, html in _styleguide_remote_html_pages(_styleguide_image_source_urls()):
        image_urls.extend(scraping.extract_original_image_urls(html, page_url))

    for url in dict.fromkeys(image_urls):
        budget = _remote_budget.get()
        if budget is not None and (len(budget.seen) >= 24 or monotonic() >= budget.deadline):
            break
        if len(gallery_images) >= _styleguide_remote_image_limit():
            break
        image = _get_or_create_remote_image(url, user)
        if image is not None:
            gallery_images.append(image)

    return gallery_images or None


def _fetch_styleguide_remote_video_media() -> tuple[str | None, str | None]:
    video_source_url = _styleguide_video_source_url()
    video_sources = [video_source_url] if video_source_url else _styleguide_image_source_urls()
    for page_url, html in _styleguide_remote_html_pages(video_sources):
        candidate_url, candidate_poster = scraping.extract_video_data(html, page_url)
        if candidate_url:
            try:
                policy = _styleguide_fetch_policy("html")
                validate_fetch_url(candidate_url, policy=policy)
                if candidate_poster:
                    validate_fetch_url(candidate_poster, policy=policy)
            except FetchError:
                continue
            return candidate_url, candidate_poster
    return None, None


def _fetch_styleguide_remote_podcast_media(
    user: User,
    transcript_url: str | None,
) -> tuple[Audio | None, dict[str, Any] | None, Image | None, str | None]:
    podcast_url = _styleguide_podcast_source_url()
    if not podcast_url:
        return None, None, None, transcript_url

    audio: Audio | None = None
    transcript_data: dict[str, Any] | None = None
    cover_image: Image | None = None
    html = _fetch_remote_html(podcast_url)
    if html is not None:
        podlove_api_url = scraping.extract_podlove_player_api_url(html, podcast_url)
        if podlove_api_url:
            try:
                podlove_data = _fetch_podlove_data(podlove_api_url)
            except _PodloveControlRefused:
                # Invalid control data refuses this podcast page's media; an
                # explicitly configured transcript source is still used.
                return None, None, None, transcript_url
            if podlove_data:
                poster_url = podlove_data.get("show", {}).get("poster")
                if poster_url:
                    cover_image = _get_or_create_remote_image(poster_url, user)
                if transcript_data is None and podlove_data.get("transcripts"):
                    transcripts = list(podlove_data["transcripts"])[: _styleguide_transcript_max_segments()]
                    transcript_data = {
                        "version": podlove_data.get("version", 1),
                        "transcripts": transcripts,
                    }
        audio_url = scraping.extract_audio_url(html)
        if audio_url:
            audio = _get_or_create_remote_audio(audio_url, user)
        cover_url = scraping.extract_cover_image_url(html, podcast_url)
        if cover_url and cover_image is None:
            cover_image = _get_or_create_remote_image(cover_url, user)

    if transcript_url is None:
        transcript_url = podcast_url.rstrip("/") + "/transcript/"
    return audio, transcript_data, cover_image, transcript_url


def _fetch_styleguide_remote_transcript_media(
    user: User,
    *,
    transcript_url: str | None,
    transcript_data: dict[str, Any] | None,
    cover_image: Image | None,
) -> tuple[dict[str, Any] | None, Image | None]:
    if not transcript_url:
        return transcript_data, cover_image

    transcript_html = _fetch_remote_html(transcript_url)
    if transcript_html is None:
        return transcript_data, cover_image

    transcript_data = scraping.extract_transcript_data(
        transcript_html, max_segments=_styleguide_transcript_max_segments()
    )
    if cover_image is None:
        cover_url = scraping.extract_cover_image_url(transcript_html, transcript_url)
        if cover_url:
            cover_image = _get_or_create_remote_image(cover_url, user)
    return transcript_data, cover_image


def _remote_acquisition_allowed() -> bool:
    """Remote files need their own durable save transaction (see ``_remote_file_save``)."""
    try:
        with transaction.atomic(durable=True):
            pass
    except RuntimeError:
        return False
    return True


@_remote_fetch_scope()
def fetch_styleguide_remote_media(user: User) -> StyleguideRemoteMedia:
    if not _styleguide_remote_media_enabled():
        return _empty_styleguide_remote_media()
    if not _remote_acquisition_allowed():
        logger.warning("Styleguide remote media skipped inside an ambient transaction; using demo content.")
        return _empty_styleguide_remote_media()

    gallery_images = _fetch_styleguide_remote_gallery_images(user)
    video_url, video_poster_url = _fetch_styleguide_remote_video_media()
    audio, transcript_data, cover_image, transcript_url = _fetch_styleguide_remote_podcast_media(
        user,
        _styleguide_transcript_source_url(),
    )
    transcript_data, cover_image = _fetch_styleguide_remote_transcript_media(
        user,
        transcript_url=transcript_url,
        transcript_data=transcript_data,
        cover_image=cover_image,
    )

    return StyleguideRemoteMedia(
        gallery_images=gallery_images,
        cover_image=cover_image,
        audio=audio,
        transcript_data=transcript_data,
        video_url=video_url,
        video_poster_url=video_poster_url,
    )
