"""Opt-in disposable feed spike; reuse the isolated typeahead seeder.

Set CAST_BENCHMARK_DB_NAME explicitly to a new disposable database, using
scripts.typeahead_benchmark_settings. Run: uv run python -m scripts.benchmark_feeds.
Never point this at a consumer database. Empty bodies make results a lower bound,
not a realistic media-heavy podcast benchmark. This does not run in normal CI.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import tracemalloc
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

if not os.environ.get("CAST_BENCHMARK_DB_NAME"):
    raise RuntimeError("Set CAST_BENCHMARK_DB_NAME to an explicit disposable benchmark database")

# Refuse consumer settings and non-disposable targets before Django can connect.
if (
    os.environ.get("DJANGO_SETTINGS_MODULE", "scripts.typeahead_benchmark_settings")
    != "scripts.typeahead_benchmark_settings"
):
    raise RuntimeError("Only isolated benchmark settings are allowed")
if os.environ.get("CAST_BENCHMARK_DB_ENGINE", "sqlite") == "postgresql":
    target = Path(os.environ.get("CAST_BENCHMARK_DB_HOST", ""))
    if os.environ["CAST_BENCHMARK_DB_NAME"] != "cast_feed_spike":
        raise RuntimeError("PostgreSQL database must be named cast_feed_spike")
else:
    target = Path(os.environ["CAST_BENCHMARK_DB_NAME"]).parent
if (
    not target.is_absolute()
    or not target.name.startswith("cast-feed-spike.")
    or target.resolve().parent
    not in {
        Path("/tmp").resolve(),
    }
):
    raise RuntimeError("Use a mktemp -d /tmp/cast-feed-spike.XXXXXX directory (SQLite file or PostgreSQL socket)")
os.environ["DJANGO_SETTINGS_MODULE"] = "scripts.typeahead_benchmark_settings"

import django  # noqa: E402

django.setup()

from django.contrib.sites.models import Site as DjangoSite  # noqa: E402
from django.core.cache import cache  # noqa: E402
from django.db import connection, connections  # noqa: E402
from django.db.backends.utils import CursorWrapper  # noqa: E402
from django.db.models import Q, QuerySet  # noqa: E402
from django.test import Client, RequestFactory, override_settings  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from django.urls import reverse  # noqa: E402

from cast import appsettings  # noqa: E402
from cast.feeds import LatestEntriesFeed, RepositoryMixin  # noqa: E402
from cast.models import Post  # noqa: E402
from cast.models.repository import FeedContext  # noqa: E402
from cast.models.repository.builders import data_for_blog_cachable  # noqa: E402
from scripts import benchmark_typeahead as seed  # noqa: E402


def feed_selections(queryset: QuerySet[Post], boundary_offset: int) -> list[tuple[str, QuerySet[Post]]]:
    boundary_date, boundary_pk = queryset.values_list("visible_date", "pk")[boundary_offset]
    deep = queryset.filter(Q(visible_date__lt=boundary_date) | Q(visible_date=boundary_date, pk__lt=boundary_pk))
    # Raw SQL bypasses Django's datetime preparation. SQLite stores naive UTC
    # strings, so an aware boundary parameter would break equal-date comparisons.
    date_field = queryset.model._meta.get_field("visible_date")
    database_date = date_field.get_db_prep_value(boundary_date, connections[queryset.db])
    tuple_deep = queryset.extra(
        where=["(cast_post.visible_date, cast_post.page_ptr_id) < (%s, %s)"], params=(database_date, boundary_pk)
    )
    deep_page, tuple_page = deep[:101], tuple_deep[:101]
    start = boundary_offset + 1
    expected = list(queryset.values_list("pk", flat=True)[start : start + 101])
    for label, page in [("deep", deep_page), ("tuple-deep", tuple_page)]:
        if list(page.values_list("pk", flat=True)) != expected:
            raise RuntimeError(f"{label} returned different ordered post IDs than the reference slice")

    return [("head", queryset[:101]), ("deep", deep_page), ("tuple-deep", tuple_page)]


ARCHIVE_SIZES = (1_000, 10_000)
CANDIDATE_INDEX = "cast_feed_spike_visible_pk"
CANDIDATE_COLUMNS = "(visible_date, page_ptr_id)"


def find_candidate_index(cursor: CursorWrapper) -> str | None:
    """Return the qualified name of the verified benchmark index, if present."""
    if connection.vendor == "sqlite":
        cursor.execute("SELECT sql FROM main.sqlite_schema WHERE name = %s COLLATE NOCASE", [CANDIDATE_INDEX])
        row = cursor.fetchone()
        if row is None:
            return None
        (definition,) = row
        expected = f"CREATE INDEX {CANDIDATE_INDEX} ON cast_post {CANDIDATE_COLUMNS}"
        cursor.execute(
            """SELECT "unique", partial FROM pragma_index_list('cast_post', 'main') WHERE name = %s COLLATE NOCASE""",
            [CANDIDATE_INDEX],
        )
        flags = cursor.fetchone()
        cursor.execute(
            """SELECT name, "desc", coll FROM pragma_index_xinfo(%s, 'main') WHERE "key" ORDER BY seqno""",
            [CANDIDATE_INDEX],
        )
        if flags == (0, 0) and cursor.fetchall() == [("visible_date", 0, "BINARY"), ("page_ptr_id", 0, "BINARY")]:
            return f"main.{CANDIDATE_INDEX}"
    else:
        cursor.execute(
            """
            SELECT quote_ident(ns.nspname) || '.' || quote_ident(candidate.relname),
                   pg_get_indexdef(candidate.oid),
                   idx.indrelid = target.oid AND idx.indisvalid AND idx.indisready
            FROM pg_class target
            JOIN pg_namespace ns ON ns.oid = target.relnamespace
            JOIN pg_class candidate ON candidate.relnamespace = ns.oid AND candidate.relname = %s
            LEFT JOIN pg_index idx ON idx.indexrelid = candidate.oid
            WHERE target.oid = 'cast_post'::regclass
            """,
            [CANDIDATE_INDEX],
        )
        row = cursor.fetchone()
        if row is None:
            return None
        name, definition, usable = row
        schema = name.rsplit(".", 1)[0]
        expected = f"CREATE INDEX {CANDIDATE_INDEX} ON {schema}.cast_post USING btree {CANDIDATE_COLUMNS}"
        unqualified = f"CREATE INDEX {CANDIDATE_INDEX} ON cast_post USING btree {CANDIDATE_COLUMNS}"
        if usable and definition in (expected, unqualified):
            return name

    raise RuntimeError(f"Unexpected definition of {CANDIDATE_INDEX}: {definition!r}; expected {expected!r}")


def configure_candidate_index(enabled: bool) -> bool:
    with connection.cursor() as cursor:
        installed = find_candidate_index(cursor)
        if enabled and installed is None:
            cursor.execute(f"CREATE INDEX {CANDIDATE_INDEX} ON cast_post {CANDIDATE_COLUMNS}")
        elif not enabled and installed is not None:
            cursor.execute(f"DROP INDEX {installed}")
        cursor.execute("ANALYZE")
        actual = find_candidate_index(cursor) is not None
    if enabled != actual:
        raise RuntimeError("Feed benchmark index state does not match the selected mode")
    return actual


@contextmanager
def candidate_index_variant(enabled: bool) -> Iterator[bool]:
    with connection.cursor() as cursor:
        initial = find_candidate_index(cursor) is not None

    error = None
    try:
        yield configure_candidate_index(enabled)
    except BaseException as exc:
        error = exc
        raise
    finally:
        if initial != enabled:
            try:
                configure_candidate_index(initial)
            except Exception as exc:
                if error is None:
                    raise
                error.add_note(f"Failed to restore the feed benchmark index: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection-only", action="store_true")
    parser.add_argument(
        "--candidate-index", action="store_true", help="Create an index only in this disposable database"
    )
    args = parser.parse_args()
    seed.seed(list(ARCHIVE_SIZES))
    # Keep overlapping benchmark variants from inheriting each other's DDL.
    with seed.benchmark_database_lock():
        DjangoSite.objects.update_or_create(pk=1, defaults={"domain": "localhost", "name": "benchmark"})
        # Apply the settings override after seeding so preflight can inspect
        # the original SETTINGS_MODULE.
        with (
            candidate_index_variant(args.candidate_index) as candidate_index,
            override_settings(ALLOWED_HOSTS=["localhost"]),
        ):
            measure_archives(args.selection_only, candidate_index)


def measure_archives(selection_only: bool, candidate_index: bool) -> None:
    client = Client()
    for size in ARCHIVE_SIZES:
        blog = seed.Blog.objects.get(slug=f"{seed.BENCHMARK_SLUG_PREFIX}{size}")
        queryset = Post.objects.live().public().descendant_of(blog).order_by("-visible_date", "-pk")
        assert queryset.count() == size, "Unexpected public archive size"
        for label, selection in feed_selections(queryset, size * 9 // 10):
            started = time.perf_counter()
            selected = list(selection.values_list("pk", flat=True))
            selection_seconds = time.perf_counter() - started
            print(
                json.dumps(
                    {
                        "db": connection.vendor,
                        "size": size,
                        "selection": label,
                        "candidate_index": candidate_index,
                        "selected": len(selected),
                        "seconds": selection_seconds,
                        "plan": selection.values_list("pk", flat=True).explain(),
                    }
                ),
                flush=True,
            )
        if selection_only:
            continue
        for repository in ["default", "django"]:
            with patch.object(appsettings, "CAST_REPOSITORY", repository):
                url = reverse("cast:latest_entries_feed", kwargs={"slug": blog.slug})
                cache.clear()
                for mode in ["cold", "warm", "selected-prototype"]:
                    rendered = 0
                    original = RepositoryMixin.item_description

                    def description(self, item):
                        nonlocal rendered
                        rendered += 1
                        return original(self, item)

                    with ExitStack() as tracing:
                        if not tracemalloc.is_tracing():
                            tracemalloc.start()
                            tracing.callback(tracemalloc.stop)
                        started = time.perf_counter()
                        with (
                            CaptureQueriesContext(connection) as queries,
                            patch.object(RepositoryMixin, "item_description", description),
                        ):
                            if mode == "selected-prototype":
                                request = RequestFactory().get(url, HTTP_HOST="localhost")
                                selected_ids = list(queryset.values_list("pk", flat=True)[:101])
                                page = queryset.filter(pk__in=selected_ids[:100])
                                if repository == "default":
                                    data = data_for_blog_cachable(
                                        request=request, blog=blog, post_queryset=page, is_paginated=False
                                    )
                                    data["blog_url"] = blog.get_url(request=request)
                                    context = FeedContext.create_from_cachable_data(data=data)
                                else:
                                    context = FeedContext.create_from_django_models(
                                        request=request, blog=blog, post_queryset=page
                                    )
                                response = LatestEntriesFeed(repository=context)(request, slug=blog.slug)
                            else:
                                response = client.get(url, HTTP_HOST="localhost")
                        elapsed = time.perf_counter() - started
                        _, peak = tracemalloc.get_traced_memory()
                    assert response.status_code == 200
                    assert response.content.count(b"<item>") == (100 if mode == "selected-prototype" else size)
                    assert rendered == (100 if mode == "selected-prototype" else 0 if mode == "warm" else size)
                    print(
                        json.dumps(
                            {
                                "db": connection.vendor,
                                "size": size,
                                "repository": repository,
                                "cache": mode,
                                "seconds": round(elapsed, 3),
                                "queries": len(queries),
                                "rendered": rendered,
                                "bytes": len(response.content),
                                "python_peak_mib": round(peak / 1024**2, 2),
                            }
                        ),
                        flush=True,
                    )


if __name__ == "__main__":
    main()
