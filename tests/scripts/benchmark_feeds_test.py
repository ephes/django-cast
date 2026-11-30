from datetime import timedelta

import pytest
from django.utils import timezone

from cast.models import Post


@pytest.fixture
def feed_benchmark(monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("CAST_BENCHMARK_DB_NAME", "/tmp/cast-feed-spike.test/feeds.sqlite3")
        env.setenv("CAST_BENCHMARK_DB_ENGINE", "sqlite")
        env.setenv("DJANGO_SETTINGS_MODULE", "scripts.typeahead_benchmark_settings")
        from scripts import benchmark_feeds

    return benchmark_feeds


@pytest.mark.django_db
def test_deep_feed_queries_check_ordered_identities_with_tied_dates(feed_benchmark, blog, monkeypatch):
    now = timezone.now()
    posts = [
        blog.add_child(instance=Post(title=f"Post {i}", visible_date=now - timedelta(days=i // 3))) for i in range(9)
    ]
    queryset = Post.objects.descendant_of(blog).order_by("-visible_date", "-pk")
    _head, deep, tuple_deep = feed_benchmark.feed_selections(queryset, 4)
    expected = [posts[i].pk for i in (3, 8, 7, 6)]
    assert list(deep[1].values_list("pk", flat=True)) == expected
    assert list(tuple_deep[1].values_list("pk", flat=True)) == expected

    extra = type(queryset).extra
    counts = []

    def reversed_comparison(self, *, where, params):
        wrong_page = extra(self, where=[where[0].replace(" < ", " > ")], params=params)
        counts.append(wrong_page.count())
        return wrong_page

    monkeypatch.setattr(type(queryset), "extra", reversed_comparison)
    with pytest.raises(RuntimeError, match="tuple-deep"):
        feed_benchmark.feed_selections(queryset, 4)
    assert counts == [len(expected)]


def catalog_contains_candidate():
    from django.db import connection

    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, "cast_post")
    return "cast_feed_spike_visible_pk" in constraints


@pytest.mark.django_db
def test_candidate_baseline_candidate_on_same_database(feed_benchmark):
    for enabled in (True, False, True):
        assert feed_benchmark.configure_candidate_index(enabled) is enabled
        assert catalog_contains_candidate() is enabled


@pytest.mark.django_db
@pytest.mark.parametrize("table_columns", ["cast_post (page_ptr_id)", "wagtailcore_page (id)"])
def test_mismatched_index_is_reported_and_preserved(feed_benchmark, table_columns):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(f"CREATE INDEX cast_feed_spike_visible_pk ON {table_columns}")
    for enabled in (True, False):
        with pytest.raises(RuntimeError, match="Unexpected definition.*cast_feed_spike_visible_pk"):
            feed_benchmark.configure_candidate_index(enabled)
    with connection.cursor() as cursor:
        cursor.execute("DROP INDEX cast_feed_spike_visible_pk")


@pytest.mark.slow
def test_selection_command_reuses_analyzed_sqlite_database():
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path
    from tempfile import TemporaryDirectory

    repo = Path(__file__).resolve().parents[2]
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CAST_", "DJANGO_"))}
    with TemporaryDirectory(prefix="cast-feed-spike.", dir="/tmp") as root:
        env["CAST_BENCHMARK_DB_NAME"] = str(Path(root) / "feeds.sqlite3")
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from scripts import benchmark_feeds as feed\n"
                "feed.ARCHIVE_SIZES = (10,)\n"
                "for flags in (['--candidate-index'], [], ['--candidate-index']):\n"
                "    sys.argv = ['benchmark_feeds', '--selection-only', *flags]\n"
                "    feed.main()\n",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert [row["candidate_index"] for row in rows] == [True] * 3 + [False] * 3 + [True] * 3
