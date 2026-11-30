from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from django.core.files.base import File
    from django.db.models.fields.files import FieldFile


class FixtureRefused(RuntimeError):
    """The selected site cannot accept the requested fixture."""


def format_timestamp_ms(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}"


def build_podlove_transcript(entries: int) -> dict[str, list[dict[str, Any]]]:
    transcripts = []
    current_ms = 0
    for idx in range(entries):
        next_ms = current_ms + 5000
        transcripts.append(
            {
                "start": format_timestamp_ms(current_ms),
                "start_ms": current_ms,
                "end": format_timestamp_ms(next_ms),
                "end_ms": next_ms,
                "speaker": "Speaker",
                "voice": "",
                "text": f"Transcript line {idx + 1} for performance testing.",
            }
        )
        current_ms = next_ms
    return {"transcripts": transcripts}


def get_owner():
    from django.contrib.auth import get_user_model

    from cast.devdata import create_user

    user_model = get_user_model()
    owner = user_model.objects.first()
    if owner is None:
        owner = create_user()
    return owner


def get_root_page():
    from wagtail.models import Site

    site = Site.objects.first()
    if site is None:
        raise FixtureRefused("No Wagtail Site found. Run migrations and create the default site first.")
    return site.root_page


def create_podcast(slug: str, title: str):
    from cast.models import Podcast

    root = get_root_page()
    if root.get_children().filter(slug=slug).exists():
        raise FixtureRefused(f"A page with slug '{slug}' already exists.")

    owner = get_owner()
    podcast = Podcast(title=title, slug=slug, owner=owner)
    root.add_child(instance=podcast)
    podcast.save_revision().publish()
    return podcast


def save_fixture_file(field: FieldFile, file: File, written_files: list[FieldFile]) -> None:
    field.save(file.name, file, save=False)
    written_files.append(field)


def create_episode(*, podcast, index: int, transcript_entries: int, written_files: list[FieldFile]):
    from django.core.files.base import ContentFile

    from cast.devdata import add_audio_to_body, create_m4a_file, create_mp3_file, create_python_body
    from cast.media_derivation import save_transcript_with_derivations
    from cast.models import Audio, Episode, Transcript
    from cast.post_media import prepare_post_media

    owner = podcast.owner
    audio = Audio(user=owner, title="Test Audio")
    save_fixture_file(audio.mp3, create_mp3_file(unique_name=True), written_files)
    save_fixture_file(audio.m4a, create_m4a_file(unique_name=True), written_files)
    audio.save()

    transcript = Transcript(audio=audio)
    payload = json.dumps(build_podlove_transcript(transcript_entries), indent=2)
    save_fixture_file(transcript.podlove, ContentFile(payload, name=f"podlove-{uuid4().hex}.json"), written_files)
    save_transcript_with_derivations(transcript)

    body = add_audio_to_body(body=create_python_body(), audio=audio)
    episode = Episode(
        title=f"Episode {index}",
        slug=f"{podcast.slug}-episode-{index}",
        owner=owner,
        podcast_audio=audio,
        body=json.dumps(body),
    )
    podcast.add_child(instance=episode)
    prepare_post_media(episode)
    episode.save_revision().publish()
    return episode


def main() -> int:
    parser = argparse.ArgumentParser(description="Create local Podlove performance data in the example site.")
    parser.add_argument("--episodes", type=int, default=5, help="Number of episodes to create.")
    parser.add_argument(
        "--transcripts",
        type=int,
        default=200,
        help="Transcript entries per episode (increase to simulate heavier payloads).",
    )
    parser.add_argument("--slug", default="show", help="Podcast slug for the list page.")
    parser.add_argument("--title", default="Performance Podcast", help="Podcast title.")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "example_site.settings.dev")

    import django

    django.setup()

    from django.db import transaction

    written_files: list[FieldFile] = []
    episodes = []
    try:
        with transaction.atomic():
            podcast = create_podcast(args.slug, args.title)
            for index in range(1, args.episodes + 1):
                episodes.append(
                    create_episode(
                        podcast=podcast, index=index, transcript_entries=args.transcripts, written_files=written_files
                    )
                )
    except FixtureRefused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except BaseException:
        for field in reversed(written_files):
            try:
                field.storage.delete(field.name)
            except Exception as exc:
                print(f"Could not remove fixture file {field.name}: {exc}", file=sys.stderr)
        raise

    print("Created podcast and episodes for Podlove performance testing.")
    print(f"List page: {podcast.url}")
    if episodes:
        print(f"Detail page: {episodes[0].url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
