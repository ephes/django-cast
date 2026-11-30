"""The typeahead benchmark seeder must not touch a database that is not a benchmark database."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.db.migrations.recorder import MigrationRecorder
from wagtail.models import Collection, Locale, Page, Site

from cast.models import Blog, Post

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def script(settings, mocker):
    """The benchmark module under its own settings contract, with ``migrate`` replaced."""
    from scripts import benchmark_typeahead

    settings.SETTINGS_MODULE = "scripts.typeahead_benchmark_settings"
    migrate = mocker.patch.object(benchmark_typeahead, "call_command")
    return benchmark_typeahead, migrate


@pytest.fixture()
def migrated_db(db):
    """The test database is built without migrations; a migrated one has their bookkeeping table."""
    # Plain SQL inside the test transaction: SQLite's schema editor cannot run there.
    with connection().cursor() as cursor:
        cursor.execute(
            "CREATE TABLE django_migrations (id integer PRIMARY KEY, app varchar(255) NOT NULL, "
            "name varchar(255) NOT NULL, applied timestamp NOT NULL)"
        )


def database_state():
    return {
        "sites": list(Site.objects.order_by("pk").values_list("pk", "hostname", "root_page_id", "is_default_site")),
        "users": list(get_user_model().objects.order_by("pk").values_list("pk", "username")),
        "pages": list(Page.objects.order_by("path").values_list("pk", "path", "slug", "title", "numchild")),
        "collections": Collection.objects.count(),
        "locales": list(Locale.objects.order_by("pk").values_list("language_code", flat=True)),
        "migrations": MigrationRecorder.Migration.objects.count()
        if MigrationRecorder(connection()).has_table()
        else 0,
    }


def connection():
    from django.db import connection as default_connection

    return default_connection


def assert_refused_without_changes(script, match):
    benchmark, migrate = script
    before = database_state()

    with pytest.raises(RuntimeError, match=match):
        benchmark.seed([2])

    migrate.assert_not_called()
    assert database_state() == before
    assert not get_user_model().objects.filter(username="typeahead-benchmark").exists()
    assert not Blog.objects.filter(slug__startswith="typeahead-benchmark-").exists()


def test_seed_refuses_a_real_site_before_migrating_or_writing(script, migrated_db, blog, site):
    # A real project: its Blog is the default Site's root page, not the tree root.
    site.root_page = blog
    site.save(update_fields=["root_page"])

    assert_refused_without_changes(script, "non-benchmark Blogs: test_blog")

    site.refresh_from_db()
    assert site.root_page_id == blog.pk


def test_seed_refuses_pages_and_users_of_a_site_without_blogs(script, migrated_db, site, user):
    home = site.root_page.add_child(instance=Page(title="Company", slug="company"))
    home.add_child(instance=Page(title="About", slug="about"))

    assert_refused_without_changes(
        script,
        r"pages outside the benchmark Blogs: company, about; 1 user account\(s\) other than typeahead-benchmark",
    )


def test_seed_refuses_a_database_with_user_accounts_only(script, migrated_db, user):
    assert_refused_without_changes(script, r"1 user account\(s\) other than typeahead-benchmark\. Nothing was changed")


STOCK_HOME = {"title": "Welcome to your new Wagtail site!", "slug": "home"}


def add_home_page(**changes):
    locale, _created = Locale.objects.get_or_create(language_code="en")
    root = Page.get_first_root_node() or Page.add_root(instance=Page(title="Root", slug="root", locale=locale))
    home = root.add_child(instance=Page(**{**STOCK_HOME, **changes}))
    Site.objects.all().delete()
    Site.objects.create(hostname="localhost", port=80, root_page=home, is_default_site=True)
    return root, home


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "Company homepage"},
        {"seo_title": "Company"},
        {"search_description": "What we do"},
        {"title": "Company homepage", "seo_title": "Company", "search_description": "What we do"},
    ],
)
def test_seed_refuses_an_edited_home_page(script, migrated_db, changes):
    _root, home = add_home_page(**changes)

    assert_refused_without_changes(script, "pages outside the benchmark Blogs: home")

    assert Site.objects.get(is_default_site=True).root_page_id == home.pk


def test_seed_refuses_a_home_page_with_a_saved_revision(script, migrated_db):
    _root, home = add_home_page()
    home.save_revision()

    assert_refused_without_changes(script, "pages outside the benchmark Blogs: home")


def test_seed_refuses_a_home_page_with_children(script, migrated_db):
    _root, home = add_home_page()
    home.add_child(instance=Page(title="Imprint", slug="imprint"))

    assert_refused_without_changes(script, "pages outside the benchmark Blogs: home, imprint")


def test_preflight_refuses_a_database_with_foreign_tables_only(script, mocker):
    benchmark, migrate = script
    mocker.patch.object(benchmark.connection.introspection, "table_names", return_value=["customer_invoice"])

    with pytest.raises(RuntimeError, match="tables without the benchmark schema"):
        benchmark.seed([2])

    migrate.assert_not_called()


@pytest.mark.parametrize(
    "foreign", ["customer_invoice", "auth_user_customer_invoice", "wagtailsearch_indexentry_fts_export"]
)
def test_seed_refuses_foreign_tables_next_to_the_benchmark_schema(script, migrated_db, foreign):
    benchmark, _migrate = script
    tables = connection().introspection.table_names()
    # The FTS tables Wagtail's SQLite search migration creates are part of the schema.
    assert benchmark.non_benchmark_content({*tables, *benchmark.SEARCH_INDEX_TABLES}) == []

    with patch.object(benchmark.connection.introspection, "table_names", return_value=[*tables, foreign]):
        assert_refused_without_changes(script, f"tables that do not belong to the benchmark schema: {foreign}")


def test_seed_refuses_a_schema_this_project_did_not_migrate(script, db):
    # Model tables exist, but no migration was ever recorded in this database.
    assert not MigrationRecorder(connection()).has_table()
    benchmark, migrate = script

    with pytest.raises(RuntimeError, match=r"tables without the benchmark schema \(missing django_migrations\)"):
        benchmark.seed([2])

    migrate.assert_not_called()


def test_seed_refuses_other_settings_before_touching_the_database(script, settings):
    # No database fixture: any query would fail this test with a different error.
    benchmark, migrate = script
    settings.SETTINGS_MODULE = "config.settings.production"

    with pytest.raises(RuntimeError, match="Refusing to seed with DJANGO_SETTINGS_MODULE=config.settings.production"):
        benchmark.seed([2])

    migrate.assert_not_called()


def test_seed_refuses_a_database_it_cannot_inspect(script, migrated_db, mocker):
    benchmark, migrate = script
    mocker.patch.object(benchmark, "non_benchmark_content", side_effect=DatabaseError("no such column"))
    before = database_state()

    with pytest.raises(RuntimeError, match="could not be checked for existing content"):
        benchmark.seed([2])

    migrate.assert_not_called()
    assert database_state() == before


def test_isolated_database_seeds_and_can_be_seeded_again(script, migrated_db):
    benchmark, migrate = script

    benchmark.seed([2])

    migrate.assert_called_once_with("migrate", interactive=False, verbosity=0)
    blog = Blog.objects.get(slug="typeahead-benchmark-2")
    assert blog.unfiltered_published_posts.count() == 2
    assert Post.objects.child_of(blog).count() == 3  # plus the restricted control
    assert Site.objects.get(is_default_site=True).root_page_id == Page.get_first_root_node().pk
    assert list(get_user_model().objects.values_list("username", flat=True)) == ["typeahead-benchmark"]

    # The seeded database is recognised as a benchmark database: adding a size works.
    benchmark.seed([2, 1])

    assert migrate.call_count == 2
    assert Blog.objects.filter(slug__startswith="typeahead-benchmark-").count() == 2
    assert benchmark.non_benchmark_content(set(connection().introspection.table_names())) == []


def test_freshly_migrated_database_with_default_home_page_seeds(script, migrated_db):
    benchmark, _migrate = script
    root, _home = add_home_page()

    benchmark.seed([1])

    assert Site.objects.get(is_default_site=True).root_page_id == root.pk
    assert Blog.objects.get(slug="typeahead-benchmark-1").unfiltered_published_posts.count() == 1


def test_empty_database_without_tables_passes_the_preflight(script, mocker):
    benchmark, _migrate = script
    mocker.patch.object(benchmark.connection.introspection, "table_names", return_value=[])

    benchmark.preflight_benchmark_database()


def run_script(tmp_path, *args, **env):
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("DJANGO_", "CAST_"))}
    environment.update(env)
    return subprocess.run(
        [sys.executable, "-m", "scripts.benchmark_typeahead", *args],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.mark.slow
def test_command_line_seeds_a_fresh_database_and_refuses_a_foreign_one(tmp_path):
    """The real entry point with real migrations on throwaway SQLite files."""
    database = tmp_path / "benchmark.sqlite3"

    first = run_script(tmp_path, "seed", "--sizes", "1", CAST_BENCHMARK_DB_NAME=str(database))
    again = run_script(tmp_path, "seed", "--sizes", "1", CAST_BENCHMARK_DB_NAME=str(database))

    assert first.returncode == 0, first.stderr
    assert again.returncode == 0, again.stderr
    assert "typeahead-benchmark-1 already has 1 posts" in again.stderr

    # Someone else's content appears in the database: the next run changes nothing.
    with sqlite3.connect(database) as raw:
        raw.execute("UPDATE wagtailcore_page SET slug = 'my-real-blog' WHERE slug = 'typeahead-benchmark-1'")
        raw.execute("UPDATE wagtailcore_site SET root_page_id = (SELECT id FROM wagtailcore_page WHERE slug = 'home')")
    before = database.read_bytes()

    refused = run_script(tmp_path, "seed", "--sizes", "1", CAST_BENCHMARK_DB_NAME=str(database))

    assert refused.returncode != 0
    assert "non-benchmark Blogs: my-real-blog" in refused.stderr
    assert database.read_bytes() == before

    # An exported settings module of another project is not overridden but rejected.
    other = tmp_path / "other.sqlite3"
    wrong_settings = run_script(
        tmp_path, "seed", "--sizes", "1", DJANGO_SETTINGS_MODULE="tests.settings", CAST_TEST_DB=str(other)
    )

    assert wrong_settings.returncode != 0
    assert "Refusing to seed with DJANGO_SETTINGS_MODULE=tests.settings" in wrong_settings.stderr
    assert not other.exists()


def test_failed_archive_seed_rolls_back_while_completed_size_is_reused(script, migrated_db, monkeypatch):
    from wagtail.models import PageViewRestriction

    benchmark, _migrate = script
    benchmark.seed([2])
    first_pk = Blog.objects.get(slug="typeahead-benchmark-2").pk
    before = database_state()
    add_facets = benchmark.add_facets

    def fail_after_facets(post_ids):
        add_facets(post_ids)
        raise RuntimeError("fixture interrupted after adding facets")

    with monkeypatch.context() as patcher:
        patcher.setattr(benchmark, "add_facets", fail_after_facets)
        with pytest.raises(RuntimeError, match="fixture interrupted"):
            benchmark.seed([2, 3])

    assert database_state() == before
    benchmark.seed([2, 3])
    first = Blog.objects.get(slug="typeahead-benchmark-2")
    second = Blog.objects.get(slug="typeahead-benchmark-3")
    assert first.pk == first_pk
    for blog, size in ((first, 2), (second, 3)):
        assert blog.unfiltered_published_posts.count() == size
        assert Post.objects.child_of(blog).count() == size + 1
        assert PageViewRestriction.objects.filter(page__in=blog.get_children(), restriction_type="login").count() == 1


@pytest.mark.parametrize("fail_setup", [False, True])
def test_concurrent_measure_waits_for_last_setup(script, monkeypatch, fail_setup):
    from threading import Barrier, Event, Lock

    benchmark, _migrate = script
    # Bound teardown if a regression strands workers at the production barrier.
    monkeypatch.setattr(benchmark, "Barrier", lambda parties: Barrier(parties, timeout=3), raising=False)
    ready = Event()
    measurement_started = Event()
    overlapping = Barrier(3, timeout=3)
    lock = Lock()
    lookups = 0
    site = object()
    sample = benchmark.Sample(1.0, 1, 1, 1)

    def get_site(*, pk):
        nonlocal lookups
        with lock:
            lookups += 1
            last = lookups == 3
        if last:
            measurement_started.wait(timeout=0.2)
            if fail_setup:
                raise RuntimeError("site lookup failed")
            ready.set()
        return site

    def measure(blog_id, thread_site, case):
        measurement_started.set()
        assert ready.is_set()
        assert thread_site is site
        overlapping.wait()
        return sample

    monkeypatch.setattr(benchmark.Site.objects, "get", get_site)
    monkeypatch.setattr(benchmark, "measure", measure)
    case = benchmark.QueryCase("test", "py")
    if fail_setup:
        with pytest.raises(RuntimeError, match="site lookup failed"):
            benchmark.concurrent_measure(1, 1, case, concurrency=3)
        assert not measurement_started.is_set()
    else:
        assert benchmark.concurrent_measure(1, 1, case, concurrency=3) == [sample] * 3


@pytest.mark.slow
def test_overlapping_seeds_reuse_one_complete_archive(tmp_path):
    database = tmp_path / "benchmark.sqlite3"
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("DJANGO_", "CAST_"))}
    environment["CAST_BENCHMARK_DB_NAME"] = str(database)
    first_script = """
from scripts import benchmark_typeahead as bench
seed_posts = bench.seed_posts
def pause_after_miss(blog, user, size):
    print("missing blog", flush=True)
    input()
    seed_posts(blog, user, size)
bench.seed_posts = pause_after_miss
bench.seed([2])
"""
    second_script = """
from scripts import benchmark_typeahead as bench
preflight = bench.preflight_benchmark_database
def announce_preflight():
    print("preflight entered", flush=True)
    preflight()
bench.preflight_benchmark_database = announce_preflight
print("starting", flush=True)
bench.seed([2])
"""
    from select import select

    def start(script):
        return subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

    def expect(process, line):
        assert select([process.stdout], [], [], 30)[0], f"timed out waiting for {line!r}"
        assert process.stdout.readline() == line

    with start(first_script) as first:
        try:
            expect(first, b"missing blog\n")
            with start(second_script) as second:
                try:
                    expect(second, b"starting\n")
                    assert not select([second.stdout], [], [], 0.5)[0], (
                        "second seed entered preflight during first seed"
                    )
                    _, first_error = first.communicate(b"\n", timeout=30)
                    second_output, second_error = second.communicate(timeout=30)
                    assert first.returncode == 0, first_error
                    assert second.returncode == 0, second_error
                    assert b"preflight entered" in second_output
                    assert b"already has 2 posts" in second_error
                finally:
                    if second.poll() is None:
                        second.kill()
        finally:
            if first.poll() is None:
                first.kill()

    with sqlite3.connect(database) as raw:
        [(blog_id, path, numchild)] = raw.execute(
            "SELECT id, path, numchild FROM wagtailcore_page WHERE slug = 'typeahead-benchmark-2'"
        )
        assert numchild == 3
        children = raw.execute(
            "SELECT id FROM wagtailcore_page WHERE path LIKE ? AND length(path) = ? ORDER BY path",
            (f"{path}%", len(path) + 4),
        ).fetchall()
        assert len(children) == 3
        assert all(child_id != blog_id for (child_id,) in children)
        assert raw.execute("SELECT page_id FROM wagtailcore_pageviewrestriction").fetchall() == [children[-1]]


@pytest.mark.parametrize("regime", ["warm", "application_cold", "concurrent"])
def test_result_count_variation_fails_gate(script, monkeypatch, regime):
    benchmark, _migrate = script
    sample = benchmark.Sample(1.0, 1, 200, 3)
    empty = benchmark.Sample(1.0, 1, 30, 0)
    samples = [sample, empty, sample]
    case = benchmark.QueryCase("broad_two_character", "py")
    from types import SimpleNamespace

    monkeypatch.setattr(benchmark.Site.objects, "get", lambda **kwargs: SimpleNamespace(pk=1))
    monkeypatch.setattr(benchmark.Blog.objects, "get", lambda **kwargs: SimpleNamespace(pk=2))
    monkeypatch.setattr(benchmark, "database_version", lambda: "test")
    monkeypatch.setattr(benchmark, "get_search_backend", object)
    monkeypatch.setattr(benchmark, "query_cases", lambda: [case])

    warm = iter([sample, *(samples if regime == "warm" else [sample] * 3)])
    cold = iter(samples if regime == "application_cold" else [sample] * 3)
    monkeypatch.setattr(benchmark, "measure", lambda *args: next(warm))
    monkeypatch.setattr(benchmark, "cold_measure", lambda *args: next(cold))
    monkeypatch.setattr(
        benchmark, "concurrent_measure", lambda *args: samples if regime == "concurrent" else [sample] * 3
    )

    report = benchmark.benchmark([2], iterations=3, cold_iterations=3, concurrency=3)
    assert not report["gate"]["passed"]
    assert any(regime in failure and "result count" in failure for failure in report["gate"]["failures"])
    summary = (
        report["concurrent_largest_archive"] if regime == "concurrent" else report["archives"]["2"][case.name][regime]
    )
    assert summary["result_count"] == 3
    assert summary["result_count_min"] == 0
    assert summary["result_count_max"] == 3
    assert summary["result_count_spread"] == 3
