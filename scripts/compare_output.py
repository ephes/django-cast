"""Compare what the public pages and feeds of two django-cast versions send, byte for byte.

    uv run python scripts/compare_output.py develop

fills a throwaway database with posts, episodes and corner cases, requests every address once with
the given Git revision and once with the working tree, and exits with 1 if any response differs.
The database is a new SQLite file; ``CAST_TEST_DB*`` from ``tests/settings.py`` selects another
empty one, such as PostgreSQL.

``--settings mysite.settings`` compares the pages in the database of an existing site instead. Run
it in the environment of that site and only on a copy: rendering may store image renditions.
"""

import argparse
import difflib
import io
import json
import os
import pickle
import re
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
HEADERS = ("Cache-Control", "Content-Type", "Location", "Vary", "X-Robots-Tag", "HX-Redirect")
HTMX = {"HTTP_HX_REQUEST": "true", "HTTP_HX_TARGET": "paging-area"}
# Values that differ in every response
VOLATILE = [
    (re.compile(rb'(name="csrfmiddlewaretoken" value=|"X-CSRFToken": |data-csrf-token=)"[^"]+"'), rb'\1"CSRF"'),
    (re.compile(rb'(name="timestamp" value=)"\d+"'), rb'\1"TIME"'),
    (re.compile(rb'(name="security_hash" value=)"[0-9a-f]+"'), rb'\1"HASH"'),
    (re.compile(rb"(gallery_token=)[\w%\-]+"), rb"\1TOKEN"),
]

Response = tuple[int, dict[str, str], bytes]
Snapshot = dict[tuple[str, str], Response]
Address = tuple[str, dict[str, str]]


def normalize(content: bytes) -> bytes:
    for pattern, replacement in VOLATILE:
        content = pattern.sub(replacement, content)
    if b"<item>" not in content and b"<entry>" not in content:
        # An empty feed carries the current time, except that of a podcast in RSS.
        clock = rb"<(updated)>[^<]*" if b"xmlns:itunes" in content else rb"<(updated|lastBuildDate)>[^<]*"
        content = re.sub(clock, rb"<\1>TIME", content)
    return content


def differences(old: Snapshot, new: Snapshot) -> Iterator[tuple[tuple[str, str], str]]:
    """Yield the address and a short diff of every response that is not the same."""
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new:
            yield key, "only requested once"
        elif old[key] != new[key]:
            before, after = (
                [str(r[0]), str(r[1]), *r[2].decode().replace("><", ">\n<").splitlines()] for r in (old[key], new[key])
            )
            lines = list(difflib.unified_diff(before, after, "old", "new", lineterm="", n=1))
            yield key, "\n".join(line[:240] for line in lines[:20])


def seed() -> None:
    """Fill an empty database. Every reader of the cast models should find something to trip over here."""
    from datetime import datetime, timedelta, timezone

    from django.contrib.auth import get_user_model
    from django.core.management import call_command
    from django.db import connection
    from taggit.models import Tag
    from wagtail.images.models import Image
    from wagtail.models import PageViewRestriction

    from cast import devdata
    from cast.models import Audio, Contributor, Episode, EpisodeContributor, Post, PostCategory, Season

    if connection.introspection.table_names():
        raise SystemExit(f"The database {connection.settings_dict['NAME']} is not empty")
    call_command("migrate", verbosity=0)
    counts = {"images": 2, "galleries": 1, "images_in_galleries": 3, "videos": 1, "audios": 2}
    start = datetime(2026, 1, 31, 12, tzinfo=timezone.utc)
    categories = [PostCategory.objects.create(name=f"Größe {n}", slug=f"category-{n}") for n in range(3)]
    for podcast in (False, True):
        blog = devdata.generate_blog_with_media(number_of_posts=12, media_numbers=counts, podcast=podcast)
        get_user_model().objects.update(first_name="Erika", last_name="Mustermann")
        Image.objects.update(description="What the picture shows")
        blog.author = "The Show"
        blog.cover_image = devdata.create_image()
        blog.save()
        posts = list((Episode if podcast else Post).objects.descendant_of(blog).order_by("pk"))
        links = "".join(f'<p><a linktype="page" id="{pk}">link</a></p>' for pk in (posts[0].pk, posts[1].pk, 999999))
        for number, post in enumerate(posts):
            post.visible_date = post.last_published_at = start + timedelta(days=20 * (number // 2))
            post.cover_image = post.images.first() if number % 3 else None
            post.cover_alt_text = "The cover"
            post.owner = post.owner if number % 5 else None
            if number % 4 == 0:
                paragraph = {"type": "overview", "value": [{"type": "paragraph", "value": links}]}
                post.body = json.dumps([paragraph, *post.body.raw_data])
            post.tags.add(f"tag {number % 4}", "Übersicht")
            post.categories.set(categories[: number % 3])
            if podcast and number % 2:
                post.season = Season.objects.get_or_create(podcast=blog, number=1, name="First")[0]
                post.external_guid = f"https://old-host.example/?p={number}&show=1"
                guest = Contributor.objects.create(display_name=f"Guest {number}", slug=f"guest-{number}")
                EpisodeContributor.objects.create(episode=post, contributor=guest)
            post.save()
        PageViewRestriction.objects.create(page=posts[2], restriction_type=PageViewRestriction.LOGIN)
        posts[3].unpublish()
    Audio.objects.update(duration=timedelta(minutes=5))
    Tag.objects.create(name="unused", slug="unused")


def addresses() -> Iterator[Address]:
    """Yield absolute URLs, so that every site of an installation answers for its own pages."""
    from django.urls import reverse
    from taggit.models import Tag
    from wagtail.models import Page

    from cast.models import Blog, PostCategory, get_template_base_dir_choices

    themes = [name for name, _label in get_template_base_dir_choices()]
    for page in Page.objects.live().filter(depth__gt=1).order_by("path"):
        if url := page.get_full_url():
            yield from ((address, {}) for address in (url, *(f"{url}?theme={name}" for name in themes)))
    facets = [f"tag_facets={slug}" for slug in Tag.objects.order_by("slug").values_list("slug", flat=True)]
    facets += [f"category_facets={c}" for c in PostCategory.objects.order_by("slug").values_list("slug", flat=True)]
    other = "page=2 page=last page=0 page=x search=test search=nothing search=&page=2 o=visible_date o=-visible_date"
    other += " date_facets=2026-01 date_facets=1999-01 date_facets=x date_after=2026-02-01 tag_facets=nothing"
    other += " tag_facets=ubersicht&category_facets=category-1&o=visible_date&utm=a&utm=b%26c&page=1"
    for blog in Blog.objects.live().order_by("path"):
        if url := blog.get_full_url():
            yield from ((f"{url}?{query}", {}) for query in [*facets, *other.split()])
            yield from ((f"{url}?{query}", HTMX) for query in ("page=1", "page=2", "tag_facets=tag-1"))
            yield urljoin(url, "/no-such-page/"), {}
            for name in ("latest_entries_feed", "latest_entries_atom_feed", "feed_detail"):
                yield urljoin(url, reverse(f"cast:{name}", args=[blog.slug])), {}
            for name in ("podcast_feed_rss", "podcast_feed_atom"):
                for audio_format in ("m4a", "mp3"):
                    yield urljoin(url, reverse(f"cast:{name}", args=[blog.slug, audio_format])), {}


def snapshot(target: str) -> None:
    """Request every address with the django-cast on the path and store the responses."""
    from django.conf import settings
    from django.test import Client, override_settings

    responses: Snapshot = {}
    # A cache of this process: the feeds of the other version must not answer, and the site keeps its own cache.
    local = "django.core.cache.backends.locmem.LocMemCache"
    caches = {alias: {"BACKEND": local, "LOCATION": alias} for alias in settings.CACHES}
    with override_settings(ALLOWED_HOSTS=["*"], SECURE_SSL_REDIRECT=False, CACHES=caches):
        for url, extra in addresses():
            parts = urlsplit(url)
            secure = parts.scheme == "https"
            port = str(parts.port or (443 if secure else 80))  # Wagtail finds the site by host and port
            client = Client(raise_request_exception=False, HTTP_HOST=parts.netloc)
            path = urlunsplit(("", "", parts.path, parts.query, ""))
            response: Any = client.get(path, secure=secure, SERVER_PORT=port, **extra)
            headers = {name: response[name] for name in HEADERS if name in response}
            responses[url, str(extra)] = (response.status_code, headers, normalize(response.content))
    Path(target).write_bytes(pickle.dumps(responses))


def compare(revision: str, settings: str | None) -> int:
    with tempfile.TemporaryDirectory(prefix="cast-compare.") as name:
        tmp = Path(name)
        archive = subprocess.run(["git", "archive", revision, "src"], cwd=ROOT, check=True, capture_output=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(tmp, filter="data")
        environment = {
            "CAST_TEST_DB": str(tmp / "db.sqlite3"),
            "CAST_TEST_MEDIA_ROOT": str(tmp / "media"),
            "CAST_TEST_PRIVATE_MEDIA_ROOT": str(tmp / "private-media"),
            **os.environ,
            "DJANGO_SETTINGS_MODULE": settings or "tests.settings",
        }

        def run(source: Path, *arguments: str) -> None:
            path = os.pathsep.join([str(source), os.getcwd() if settings else str(ROOT)])
            command = [sys.executable, __file__, *arguments]
            subprocess.run(command, check=True, env={**environment, "PYTHONPATH": path})

        if settings is None:
            run(ROOT / "src", "--seed")
        snapshots = []
        for source, target in ((tmp / "src", tmp / "old"), (ROOT / "src", tmp / "new")):
            run(source, "--snapshot", str(target))
            snapshots.append(pickle.loads(target.read_bytes()))
    different = list(differences(*snapshots))
    for (url, extra), diff in different:
        print(f"\n=== {url} {extra}\n{diff}")
    statuses = Counter(status for status, _headers, _content in snapshots[1].values())
    print(f"\n{len(snapshots[1])} addresses, {len(different)} different, status codes {dict(statuses)}")
    return 1 if different or statuses[500] or not snapshots[1] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("revision", nargs="?", help="Git revision to compare the working tree with")
    parser.add_argument("--settings", help="settings module of an existing site")
    parser.add_argument("--seed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--snapshot", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.seed or options.snapshot:
        import django

        django.setup()
        return seed() or 0 if options.seed else snapshot(options.snapshot) or 0
    if not options.revision:
        parser.error("name a Git revision")
    return compare(options.revision, options.settings)


if __name__ == "__main__":
    sys.exit(main())
