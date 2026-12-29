import hashlib
import io
import json
import os
import re
import shutil
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytz
from django.apps import apps
from django.conf import settings as django_settings
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models.fields.files import FieldFile
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from django_comments import get_model as get_comments_model
from django_htmx.middleware import HtmxDetails
from rest_framework.test import APIClient
from wagtail.images.models import Image, Rendition
from wagtail.models import Collection, GroupCollectionPermission, GroupPagePermission, Locale, Page, Site
from wagtail.models.sites import SITE_ROOT_PATHS_CACHE_KEY, SITE_ROOT_PATHS_CACHE_VERSION

from cast import appsettings
from cast.devdata import create_transcript
from cast.models import Audio, ChapterMark, ItunesArtWork
from cast.models.theme import _clear_template_base_dir_choices_cache
from cast.private_storage import PrivateFileSystemStorage, get_private_filesystem_storage

from .factories import (
    BlogFactory,
    EpisodeFactory,
    PodcastFactory,
    PostFactory,
    UserFactory,
    VideoFactory,
)

_dropped_stale_test_db = False
_test_db_fingerprint = None
_test_db_ready = False

# Memory addresses in reprs of default callables, validators etc. differ per
# process and would make every fingerprint unique.
_MEMORY_ADDRESS_RE = re.compile(r" at 0x[0-9a-f]+")


def _reusable_test_db_path():
    """Path of the reused sqlite test database, or None if it is not file based sqlite."""
    database = django_settings.DATABASES["default"]
    if "sqlite3" not in database["ENGINE"]:
        return None
    name = database.get("TEST", {}).get("NAME") or database["NAME"]
    if not name or str(name) == ":memory:" or str(name).startswith("file:"):
        return None
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker and not str(name).endswith(f"_{worker}"):
        name = f"{name}_{worker}"
    return Path(name)


def _sqlite_db_has_tables(db_path):
    """Whether the sqlite file exists and contains at least one table.

    Uses the sqlite3 module directly in read-only mode: a Django connection
    would create an empty file as a side effect.
    """
    import sqlite3

    if not db_path.is_file():
        return False
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            (count,) = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return count > 0


def _test_db_is_set_up():
    """Whether the default connection reaches a database with tables.

    The worker's file from an earlier run is not enough: when no collected test
    uses the database, pytest-django does not switch the connection of an xdist
    worker to that file, and it still points to the one without the suffix.
    """
    db_path = _reusable_test_db_path()
    if db_path is None:
        return True
    return Path(connection.settings_dict["NAME"]) == db_path and _sqlite_db_has_tables(db_path)


def _schema_fingerprint():
    """Hash what the test database schema is built from.

    ``--no-migrations`` builds the schema straight from the current models, so
    their state is what has to match the reused database. The migration files
    are hashed as well: they change together with dependency upgrades and are
    the cheapest signal for them.
    """
    from django.db.migrations.state import ProjectState

    digest = hashlib.sha256()
    for app_config in sorted(apps.get_app_configs(), key=lambda config: config.label):
        migrations_dir = Path(app_config.path) / "migrations"
        if not migrations_dir.is_dir():
            continue
        for migration in sorted(migrations_dir.glob("*.py")):
            digest.update(f"{app_config.label}/{migration.name}".encode())
            digest.update(migration.read_bytes())
    state = ProjectState.from_apps(apps)
    for model_key in sorted(state.models):
        model_state = state.models[model_key]
        digest.update(repr(model_key).encode())
        for field_name, field in model_state.fields.items():
            description = _MEMORY_ADDRESS_RE.sub("", repr(field.deconstruct()))
            digest.update(f"{field_name}:{description}".encode())
        options = _MEMORY_ADDRESS_RE.sub("", repr(sorted(model_state.options.items(), key=lambda item: item[0])))
        digest.update(options.encode())
    return digest.hexdigest()


def pytest_configure(config):
    """Drop the reused test database when it no longer matches the code.

    ``--reuse-db`` keeps the database file between runs and ``--no-migrations``
    builds it straight from the models, so nothing ever updates its schema.
    A new cast migration, a model edit, or an upgraded dependency therefore
    left developers with cryptic failures until they deleted the file by hand.
    Remembering which schema state built the database and deleting it when
    that changes makes pytest-django create it from scratch instead.
    """
    global _dropped_stale_test_db, _test_db_fingerprint

    db_path = _reusable_test_db_path()
    if db_path is None:
        return
    fingerprint_path = db_path.with_name(f"{db_path.name}.fingerprint")
    _test_db_fingerprint = _schema_fingerprint()
    stored = fingerprint_path.read_text() if fingerprint_path.is_file() else None
    if stored != _test_db_fingerprint and db_path.is_file():
        # sqlite keeps its journal/wal/shm data in sibling files
        for stale in [db_path, *db_path.parent.glob(f"{db_path.name}-*")]:
            stale.unlink(missing_ok=True)
        _dropped_stale_test_db = True
    # The fingerprint only means something next to a completely built database.
    # Whenever this run is going to (re)build one - because the stored value
    # was stale, the file is absent or table-less, or ``--create-db`` asks for
    # it - remove the record now and let pytest_sessionfinish write it back
    # after the build completed. An interrupted build then leaves no
    # fingerprint behind, so the next run drops the partial file.
    if (
        stored != _test_db_fingerprint
        or not _sqlite_db_has_tables(db_path)
        or config.getoption("--create-db", default=False)
    ):
        fingerprint_path.unlink(missing_ok=True)


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup):
    """Observe that pytest-django finished creating (or verifying) the database.

    Only after this fixture has run is the database known to be complete -
    a pytest exit status cannot distinguish failed tests from a failed
    database setup, so it must not gate the fingerprint on its own.
    """
    global _test_db_ready
    _test_db_ready = True
    yield


def pytest_sessionfinish(session):
    """Record the schema fingerprint once database creation is known to have completed."""
    if _test_db_fingerprint is None or not _test_db_ready:
        return
    db_path = _reusable_test_db_path()
    # A session whose collected tests never used the database sets up no
    # database at all - never fingerprint an empty or partial file.
    if db_path is None or not _sqlite_db_has_tables(db_path):
        return
    db_path.with_name(f"{db_path.name}.fingerprint").write_text(_test_db_fingerprint)


def pytest_report_header():
    """Explain the slower run when the database had to be thrown away."""
    if _dropped_stale_test_db:
        return "test database: schema state changed, dropped the reused database"
    return None


@pytest.fixture(scope="session", autouse=True)
def isolated_temporary_directory(tmp_path_factory):
    """Keep temporary files local to this worker and its children."""
    directory = str(tmp_path_factory.mktemp("system-temp"))
    previous_directory = tempfile.tempdir
    previous_environment = os.environ.get("TMPDIR")
    tempfile.tempdir = directory
    os.environ["TMPDIR"] = directory
    try:
        yield
    finally:
        tempfile.tempdir = previous_directory
        if previous_environment is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = previous_environment


@pytest.fixture()
def api_client():
    """A fresh APIClient per test.

    Function-scoped on purpose: a shared client accumulates state (session
    cookies from ``login()``, forced authentication) and leaks it into later
    tests, causing order-dependent failures under randomized test ordering.
    """
    return APIClient()


@pytest.fixture()
def fixture_dir():
    current_directory = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(current_directory, "fixtures")


# Public and private media root, the environment variable tox uses to point it at a
# per-environment directory, and the prefix for the per-session fallback directory.
MEDIA_ROOT_SETTINGS = (
    ("MEDIA_ROOT", "CAST_TEST_MEDIA_ROOT", "media"),
    ("CAST_PRIVATE_MEDIA_ROOT", "CAST_TEST_PRIVATE_MEDIA_ROOT", "private-media"),
)


def _remove_media_roots(roots):
    for root in roots:
        shutil.rmtree(root, ignore_errors=True)


def private_storage_fields():
    """Model file fields bound to the default private filesystem storage.

    ``FileField`` calls a callable ``storage`` argument once, while the model class is
    being created, so these fields keep the storage instance built from the settings that
    were active at import time. Unlike ``default_storage`` - a lazy wrapper that follows
    ``MEDIA_ROOT`` - they ignore a later ``override_settings``, which is why
    ``isolated_media_files`` rebinds them.
    """
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(getattr(field, "storage", None), PrivateFileSystemStorage):
                yield field


@pytest.fixture(scope="session", autouse=True)
def isolated_media_files(tmp_path_factory):
    """Give every test session media roots it does not share with another session.

    tox exports ``CAST_TEST_MEDIA_ROOT`` / ``CAST_TEST_PRIVATE_MEDIA_ROOT`` so each
    environment gets its own stable directory under ``.tox`` (see
    ``backlog/2026-08-10-test-media-root-isolation.md``). The next run of the same
    environment reuses that directory, so it is still wiped before and after the
    session.

    Without an override the root comes from pytest's per-session temporary directory
    instead of the fixed ``tests/media`` path, and needs no wiping. Two concurrent
    plain ``pytest`` runs in the same checkout - an agent session and a terminal, say
    - therefore no longer delete each other's uploads mid-run.

    Yields the effective roots as ``{setting name: path}``, so a test can assert against
    them without depending on the live settings.
    """
    overrides = {}
    configured_roots = []
    for setting_name, env_var, prefix in MEDIA_ROOT_SETTINGS:
        if env_var in os.environ:
            configured_roots.append(getattr(django_settings, setting_name))
        else:
            overrides[setting_name] = str(tmp_path_factory.mktemp(prefix))
    _remove_media_roots(configured_roots)
    with override_settings(**overrides):
        session_private_storage = get_private_filesystem_storage(django_settings.CAST_PRIVATE_MEDIA_ROOT)
        fields = list(private_storage_fields())
        original_storages = [field.storage for field in fields]
        for field in fields:
            field.storage = session_private_storage
        try:
            yield {setting_name: getattr(django_settings, setting_name) for setting_name, _, _ in MEDIA_ROOT_SETTINGS}
        finally:
            for field, original_storage in zip(fields, original_storages, strict=True):
                field.storage = original_storage
            _remove_media_roots(configured_roots)


@pytest.fixture(scope="session", autouse=True)
def ensure_wagtail_roots(django_db_setup, django_db_blocker):
    """Bootstrap Wagtail essentials when the test DB starts empty.

    When the collected tests don't use the database, pytest-django sets up no
    database at all, so there is no schema to bootstrap into - and nothing that
    would need the roots. Skip instead of failing on the missing tables.
    """
    if not _test_db_is_set_up():
        return
    with django_db_blocker.unblock():
        language_code = getattr(django_settings, "LANGUAGE_CODE", "en")
        locale, _created = Locale.objects.get_or_create(language_code=language_code)
        base_language_code = language_code.split("-")[0]
        if base_language_code != language_code:
            Locale.objects.get_or_create(language_code=base_language_code)

        root_page = Page.get_first_root_node()
        if root_page is None:
            root_page = Page.add_root(instance=Page(title="Root", slug="root", locale=locale))

        if Collection.get_first_root_node() is None:
            Collection.add_root(instance=Collection(name="Root"))

        default_site = Site.objects.filter(is_default_site=True).first()
        if default_site is None:
            Site.objects.create(hostname="localhost", port=80, root_page=root_page, is_default_site=True)
        elif default_site.root_page_id is None:
            default_site.root_page = root_page
            default_site.save(update_fields=["root_page"])

        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                # With --reuse-db + --no-migrations we sometimes inherit a non-FTS table
                # at `wagtailsearch_indexentry_fts`. That breaks search indexing setup.
                # Only rebuild when the existing schema is wrong; otherwise keep it intact.
                cursor.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='wagtailsearch_indexentry_fts'"
                )
                row = cursor.fetchone()
                if row is None:
                    table_is_broken = False
                    # Table is absent (fresh or incomplete reused DB), so just create it.
                    needs_bootstrap = True
                else:
                    table_sql = row[0] or ""
                    table_is_broken = "VIRTUAL TABLE" not in table_sql.upper()
                    needs_bootstrap = table_is_broken

                if table_is_broken:
                    cursor.execute("DROP TRIGGER IF EXISTS insert_wagtailsearch_indexentry_fts")
                    cursor.execute("DROP TRIGGER IF EXISTS update_wagtailsearch_indexentry_fts")
                    cursor.execute("DROP TRIGGER IF EXISTS delete_wagtailsearch_indexentry_fts")
                    cursor.execute("DROP TABLE IF EXISTS wagtailsearch_indexentry_fts")

                if needs_bootstrap:
                    cursor.execute(
                        "CREATE VIRTUAL TABLE wagtailsearch_indexentry_fts USING fts5(autocomplete, body, title)"
                    )
                    cursor.execute(
                        "CREATE TRIGGER IF NOT EXISTS insert_wagtailsearch_indexentry_fts "
                        "AFTER INSERT ON wagtailsearch_indexentry "
                        "BEGIN INSERT INTO wagtailsearch_indexentry_fts(title, body, autocomplete, rowid) "
                        "VALUES (NEW.title, NEW.body, NEW.autocomplete, NEW.id); END"
                    )
                    cursor.execute(
                        "CREATE TRIGGER IF NOT EXISTS update_wagtailsearch_indexentry_fts "
                        "AFTER UPDATE ON wagtailsearch_indexentry "
                        "BEGIN UPDATE wagtailsearch_indexentry_fts SET title=NEW.title, body=NEW.body, "
                        "autocomplete=NEW.autocomplete WHERE rowid=NEW.id; END"
                    )
                    cursor.execute(
                        "CREATE TRIGGER IF NOT EXISTS delete_wagtailsearch_indexentry_fts "
                        "AFTER DELETE ON wagtailsearch_indexentry "
                        "BEGIN DELETE FROM wagtailsearch_indexentry_fts WHERE rowid=OLD.id; END"
                    )
                    cursor.execute(
                        "INSERT INTO wagtailsearch_indexentry_fts(rowid, title, body, autocomplete) "
                        "SELECT id, title, body, autocomplete FROM wagtailsearch_indexentry"
                    )


@pytest.fixture(scope="session")
def baseline_site_root_paths_cache(django_db_setup, django_db_blocker):
    # When the collected tests don't use the database, pytest-django sets up
    # no database at all - an empty baseline is fine for such a session.
    if not _test_db_is_set_up():
        return []
    with django_db_blocker.unblock():
        root_paths = Site.get_site_root_paths()
    return [tuple(root_path) for root_path in root_paths]


@pytest.fixture(autouse=True)
def isolated_cache():
    """Start every test with an empty cache.

    The locmem cache lives as long as the test process, and the database
    rollback after a test does not touch it. The feed routes cache their
    responses under the feed URL, and fixtures reuse blog and post slugs, so a
    feed cached by one test would be served to a later test whose database
    holds different entries.
    """
    cache.clear()


@pytest.fixture(autouse=True)
def restore_site_root_paths_cache(isolated_cache, baseline_site_root_paths_cache):
    cache.set(
        SITE_ROOT_PATHS_CACHE_KEY,
        baseline_site_root_paths_cache,
        3600,
        version=SITE_ROOT_PATHS_CACHE_VERSION,
    )
    yield
    cache.set(
        SITE_ROOT_PATHS_CACHE_KEY,
        baseline_site_root_paths_cache,
        3600,
        version=SITE_ROOT_PATHS_CACHE_VERSION,
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Keep cast.appsettings reading Django settings across tests.

    Tests override settings by assigning to ``cast.appsettings`` directly or
    through ``monkeypatch.setattr``. Depending on the pytest version, undoing
    such a patch either restores the previous value as a real module attribute
    (pytest < 9.2), which then shadows ``appsettings.__getattr__`` and hides
    later ``settings.NAME`` changes, or deletes the module attribute (pytest >=
    9.2). An autouse fixture cannot clean this up reliably: pytest-django's
    autouse fixtures request ``monkeypatch`` first, so ``monkeypatch`` is torn
    down after every project fixture. Dropping the leftovers once all fixtures
    of the test are torn down works for both behaviors.
    """
    try:
        return (yield)
    finally:
        for name in appsettings.CAST_SETTING_REGISTRY:
            vars(appsettings).pop(name, None)


@pytest.fixture(autouse=True)
def _clear_theme_cache():
    """Clear the template base dir choices cache before and after each test."""
    _clear_template_base_dir_choices_cache()
    yield
    _clear_template_base_dir_choices_cache()


@pytest.fixture()
def s3_style_fieldfile_reopen_guard(mocker):
    """Patch FieldFile.open to mimic storage files that cannot reopen in a different mode."""
    original_open = FieldFile.open

    def enable():
        def guarded_open(self, mode="rb"):
            field_name = getattr(getattr(self, "field", None), "name", "")
            if field_name not in {"podlove", "dote", "vtt"}:
                return original_open(self, mode)
            previous_mode = getattr(self, "_cast_test_open_mode", None)
            if getattr(self, "_file", None) is not None and previous_mode is not None and previous_mode != mode:
                raise ValueError("Cannot reopen file with a new mode.")
            result = original_open(self, mode)
            self._cast_test_open_mode = mode
            return result

        return mocker.patch.object(FieldFile, "open", guarded_open)

    return enable


# Image testing stuff
def create_1_px_image():
    # This is a 1x1 black png
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00"
        b"\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
        b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc````"
        b"\x00\x00\x00\x05\x00\x01\xa5\xf6E@\x00\x00"
        b"\x00\x00IEND\xaeB`\x82"
    )
    return png


@pytest.fixture()
def image_1px():
    png = create_1_px_image()
    simple_png = SimpleUploadedFile(name="test.png", content=png, content_type="image/png")
    return simple_png


@pytest.fixture()
def image_1px_io():
    png = create_1_px_image()
    bio_file = io.BytesIO(png)
    bio_file.name = "test_image.png"
    bio_file.seek(0)
    return bio_file


def read_test_mp4(fixture_dir):
    with open(os.path.join(fixture_dir, "test.mp4"), "rb") as f:
        mp4 = f.read()
    return mp4


@pytest.fixture()
def minimal_mp4(fixture_dir):
    mp4 = read_test_mp4(fixture_dir)
    simple_mp4 = SimpleUploadedFile(name="test.mp4", content=mp4, content_type="video/mp4")
    return simple_mp4


def create_small_rgb():
    # this is a small test jpeg
    from PIL import Image

    img = Image.new("RGB", (200, 200), (255, 0, 0, 0))
    return img


@pytest.fixture()
def small_jpeg_io():
    rgb = create_small_rgb()
    im_io = io.BytesIO()
    rgb.save(im_io, format="JPEG", quality=60, optimize=True, progressive=True)
    im_io.name = "test_image.jpg"
    im_io.seek(0)
    return im_io


# Audio testing stuff
def read_test_m4a(fixture_dir):
    with open(os.path.join(fixture_dir, "test.m4a"), "rb") as f:
        m4a = f.read()
    return m4a


@pytest.fixture()
def m4a_audio(fixture_dir):
    m4a = read_test_m4a(fixture_dir)
    simple_m4a = SimpleUploadedFile(name="test.m4a", content=m4a, content_type="audio/mp4")
    return simple_m4a


@pytest.fixture()
def podlove_transcript():
    podlove = {
        "transcripts": [
            {
                "start": "00:00:00.620",
                "start_ms": 620,
                "end": "00:00:05.160",
                "end_ms": 5160,
                "speaker": "",
                "voice": "",
                "text": "Ja, hallo liebe Hörerinnen und Hörer. Willkommen beim Python-Podcast in der 5ten Episode.",
            }
        ]
    }
    return SimpleUploadedFile(
        name="pp_05.podlove.json", content=json.dumps(podlove).encode("utf-8"), content_type="application/json"
    )


# Models
@pytest.fixture()
def user(db):
    user = UserFactory()
    user._password = "password"
    return user


@pytest.fixture()
def authenticated_client(client, user):
    assert client.login(username=user.username, password=user._password)
    return client


@pytest.fixture()
def admin_user(db):
    user = UserFactory(is_staff=True, is_superuser=False)
    user._password = "password"
    group, _created = Group.objects.get_or_create(name="Moderators")
    group.permissions.set(Permission.objects.all())
    root_collection = Collection.get_first_root_node()
    assert root_collection is not None
    for codename in (
        "add_audio",
        "change_audio",
        "choose_audio",
        "delete_audio",
        "add_video",
        "change_video",
        "choose_video",
        "delete_video",
        "add_transcript",
        "change_transcript",
        "choose_transcript",
        "delete_transcript",
    ):
        permission = Permission.objects.get(codename=codename, content_type__app_label="cast")
        GroupCollectionPermission.objects.get_or_create(group=group, collection=root_collection, permission=permission)
    root_page = Page.get_first_root_node()
    if root_page is not None:
        for codename in ("add_page", "change_page", "publish_page", "lock_page", "unlock_page"):
            permission = Permission.objects.get(codename=codename, content_type__app_label="wagtailcore")
            GroupPagePermission.objects.get_or_create(group=group, page=root_page, permission=permission)
    group.user_set.add(user)
    return user


@pytest.fixture()
def admin_client(client, admin_user):
    assert client.login(username=admin_user.username, password=admin_user._password)
    return client


@pytest.fixture()
def image(db, image_1px):
    collection = Collection.get_first_root_node()
    if collection is None:
        collection = Collection.add_root(instance=Collection(name="Root"))
    image = Image(title="test", file=image_1px, collection=collection)
    image.save()
    return image


@pytest.fixture()
def itunes_artwork(image_1px):
    ia = ItunesArtWork(original=image_1px)
    ia.save()
    return ia


@pytest.fixture()
def audio(user, m4a_audio, settings):
    settings.DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"
    m4a_path = os.path.join(settings.MEDIA_ROOT, "cast_audio", m4a_audio.name)
    if os.path.exists(m4a_path):
        os.unlink(m4a_path)
    audio = Audio(user=user, m4a=m4a_audio, title="foobar audio")
    audio.save()
    teardown_path = audio.m4a.path  # save path to unlink if audio.m4a is set to None
    yield audio
    # teardown
    try:
        os.unlink(teardown_path)
    except FileNotFoundError:
        pass


@pytest.fixture()
def chaptermarks(audio):
    cms = [
        ("00:01:01.234", "introduction", "", ""),
        ("00:03:05.567", "coughing", "https://google.com", ""),
        ("00:02:05.567", "wrong order", "", ""),
    ]
    results = []
    for start, title, href, image in cms:
        results.append(ChapterMark.objects.create(audio=audio, start=start, title=title))
    return results


@pytest.fixture()
def transcript(audio):
    return create_transcript(audio=audio)


@pytest.fixture()
def pg_editor_actors(transactional_db, settings, request):
    """Restore roots flushed by earlier threaded tests before requesting actors."""
    restore_flushed_wagtail_roots(settings.LANGUAGE_CODE)
    # blog requests site, which recreates the default Site against the restored root.
    return request.getfixturevalue("admin_user"), request.getfixturevalue("blog")


def restore_flushed_wagtail_roots(language_code: str) -> Page:
    """Recreate the regional/base locales, page root and collection root after a flush."""
    locale, _ = Locale.objects.get_or_create(language_code=language_code)
    Locale.objects.get_or_create(language_code=language_code.split("-")[0])
    root_page = Page.get_first_root_node()
    if root_page is None:
        root_page = Page.add_root(instance=Page(title="Root", slug="root", locale=locale))
    if Collection.get_first_root_node() is None:
        Collection.add_root(instance=Collection(name="Root"))
    return root_page


@pytest.fixture()
def site(db, ensure_wagtail_roots):
    # `ensure_wagtail_roots` is the source of truth for root page + default site bootstrap.
    # This fixture only returns/repairs the current default site if tests removed it.
    site = Site.objects.filter(is_default_site=True, root_page__isnull=False).first()
    if site is not None:
        return site
    # A transactional test may have flushed the session bootstrap (opt-in browser
    # journeys run back to back): restore locales and roots first.
    root_page = restore_flushed_wagtail_roots(django_settings.LANGUAGE_CODE)
    orphan_site = Site.objects.filter(root_page__isnull=True).first()
    if orphan_site is not None:
        orphan_site.root_page = root_page
        orphan_site.is_default_site = True
        orphan_site.save(update_fields=["root_page", "is_default_site"])
        return orphan_site
    return Site.objects.create(hostname="localhost", port=80, root_page=root_page, is_default_site=True)


@pytest.fixture()
def blog(user, site):
    return BlogFactory(owner=user, title="test blog", slug="test_blog", parent=site.root_page)


@pytest.fixture()
def podcast(user, site):
    return PodcastFactory(
        owner=user, title="test podcast", subtitle="test subtitle", slug="test_podcast", parent=site.root_page
    )


@pytest.fixture()
def podcast_with_cover_image(user, site, image):
    return PodcastFactory(
        owner=user, title="test podcast", slug="test_podcast", parent=site.root_page, cover_image=image
    )


@pytest.fixture()
def podcast_with_artwork(user, itunes_artwork, site):
    return PodcastFactory(
        owner=user,
        title="test podcast",
        slug="test_podcast",
        itunes_artwork=itunes_artwork,
        parent=site.root_page,
    )


@pytest.fixture()
def podcast_with_itunes_categories(user, site):
    categories = {"foo": ["baz"]}
    return PodcastFactory(
        owner=user,
        title="test blog",
        slug="test_blog",
        itunes_categories=json.dumps(categories),
        parent=site.root_page,
    )


@pytest.fixture()
def post_data():
    return {"title": "foobar", "content": "blub", "explicit": "2"}


@pytest.fixture()
def post_data_wagtail():
    return {
        "action-publish": "action-publish",
        "body-0-deleted": "",
        "body-0-order": "0",
        "body-0-type": "overview",
        "body-0-value-0-deleted": "",
        "body-0-value-0-order": "0",
        "body-0-value-0-type": "paragraph",
        "body-0-value-0-value": json.dumps(
            {
                "blocks": [
                    {
                        "key": "00000",
                        "text": "overview heading",
                        "type": "header-two",
                        "depth": 0,
                        "inlineStyleRanges": [],
                        "entityRanges": [],
                        "data": {},
                    }
                ],
                "entityMap": {},
            }
        ),
        "body-0-value-count": "1",
        "body-count": "1",
        "slug": "new-post",
        "title": "new post",
        "visible_date": "2021-08-17 08:13",
    }


@pytest.fixture()
def python_body():
    return [
        {
            "type": "overview",
            "value": [
                {
                    "type": "paragraph",
                    "value": "<h2>in_all heading</h2>",
                }
            ],
        },
        {
            "type": "detail",
            "value": [
                {
                    "type": "paragraph",
                    "value": "<h2>only_in_detail heading</h2>",
                }
            ],
        },
    ]


@pytest.fixture()
def body(python_body):
    return json.dumps(python_body)


@pytest.fixture()
def body_with_gallery(python_body, gallery):
    gallery_body = deepcopy(python_body)
    image_items = []
    for image in gallery:
        image_items.append({"id": str(uuid4()), "type": "item", "value": image.pk})
    gallery_with_layout = {"layout": "default", "gallery": image_items}
    gallery_body[0]["value"].append({"id": str(uuid4()), "type": "gallery", "value": gallery_with_layout})
    return json.dumps(gallery_body)


@pytest.fixture
def body_with_video(python_body, video):
    video_body = deepcopy(python_body)
    video_body[0]["value"].append({"type": "video", "value": video.id})
    return json.dumps(video_body)


@pytest.fixture
def body_with_audio(python_body, audio):
    audio_body = deepcopy(python_body)
    audio_body[0]["value"].append({"type": "audio", "value": audio.id})
    return json.dumps(audio_body)


@pytest.fixture
def body_with_image(python_body, image):
    image_body = deepcopy(python_body)
    image_body[0]["value"].append({"type": "image", "value": image.id})
    return json.dumps(image_body)


@pytest.fixture()
def post(blog, body):
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        body=body,
    )


@pytest.fixture()
def post_with_gallery(blog, body_with_gallery):
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        body=body_with_gallery,
    )


@pytest.fixture
def post_with_video(blog, body_with_video):
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        body=body_with_video,
    )


@pytest.fixture
def post_with_audio(blog, body_with_audio):
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        body=body_with_audio,
    )


@pytest.fixture
def post_with_image(blog, body_with_image):
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        body=body_with_image,
    )


@pytest.fixture()
def unpublished_post(blog):
    post = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
    )
    post.unpublish()
    post.refresh_from_db()
    return post


@pytest.fixture()
def unpublished_episode_without_audio(episode):
    episode.podcast_audio = None
    episode.unpublish()
    episode.refresh_from_db()
    return episode


@pytest.fixture()
def post_with_date(blog):
    visible_date = pytz.timezone("Europe/Berlin").localize(datetime(2018, 1, 1, 8))
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry",
        visible_date=visible_date,
    )


@pytest.fixture()
def post_with_different_date(blog):
    visible_date = pytz.timezone("Europe/Berlin").localize(datetime(2019, 1, 1, 8))
    return PostFactory(
        owner=blog.owner,
        parent=blog,
        title="test entry",
        slug="test-entry-alt",
        visible_date=visible_date,
    )


@pytest.fixture()
def post_with_search(blog, python_body):
    search_body = deepcopy(python_body)
    query = "only_in_search"
    search_body[-1]["value"][0]["value"] = f"{query} foobar"
    body = json.dumps(search_body)
    post = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="asdf",
        slug="test-entry-with-search",
        visible_date=timezone.now(),
        body=body,
    )
    post.query = query
    return post


@pytest.fixture()
def episode(podcast, audio, body):
    return EpisodeFactory(
        owner=podcast.owner,
        parent=podcast,
        title="test podcast episode",
        slug="test-podcast-entry",
        podcast_audio=audio,
        body=body,
    )


@pytest.fixture()
def episode_with_artwork(podcast_with_artwork, audio, body):
    return EpisodeFactory(
        owner=podcast_with_artwork.owner,
        parent=podcast_with_artwork,
        title="test podcast episode",
        slug="test-podcast-entry",
        podcast_audio=audio,
        body=body,
    )


@pytest.fixture()
def episode_with_podcast_with_cover_image(podcast_with_cover_image, audio, body):
    podcast = podcast_with_cover_image
    return EpisodeFactory(
        owner=podcast.owner,
        parent=podcast,
        title="test podcast episode",
        slug="test-podcast-entry",
        podcast_audio=audio,
        body=body,
    )


@pytest.fixture()
def podcast_episode_with_same_audio(blog, audio, body):
    return EpisodeFactory(
        owner=blog.owner,
        parent=blog,
        title="test podcast episode 2",
        slug="test-podcast-entry2",
        podcast_audio=audio,
        body=body,
    )


@pytest.fixture()
def podcast_episode_with_different_visible_date(podcast, audio):
    visible_date = pytz.timezone("Europe/Berlin").localize(datetime(2019, 1, 1, 8))
    return EpisodeFactory(
        owner=podcast.owner,
        parent=podcast,
        title="test podcast episode",
        slug="test-podcast-entry",
        visible_date=visible_date,
        podcast_audio=audio,
    )


@pytest.fixture()
def test_templ():
    return """
        {% lorem %}
    """


@pytest.fixture()
def img_templ():
    return """
        {{% load cast_extras %}}
        {{% image {} %}}
    """


@pytest.fixture()
def video(user):
    video = VideoFactory.build()
    video.title = "video title"
    video.user = user
    video.save(poster=False)
    return video


@pytest.fixture
def video_without_original(video):
    video.original = None
    video.save()
    return video


@pytest.fixture
def audio_without_m4a(audio):
    audio.m4a = None
    audio.save()
    return audio


@pytest.fixture
def video_without_file(video):
    video.original.delete()
    video.original.name = "does_not_exist"
    video.save()
    return video


@pytest.fixture()
def gallery(image):
    return [image]


# Mocks
class DummyHandler:
    def __init__(self):
        self.se = {}
        self.ee = set()
        self.aqe = {}

    def startElement(self, name, value):
        self.se[name] = value

    def endElement(self, name):
        self.ee.add(name)

    def addQuickElement(self, *args, attrs=None):
        name = args[0]
        value = None
        if len(args) > 1:
            value = args[1]
        self.aqe[name] = (value, attrs)


@pytest.fixture()
def dummy_handler():
    return DummyHandler()


@pytest.fixture
def simple_request(rf):
    request = rf.get("/")
    request.htmx = HtmxDetails(request)
    request.session = {}
    return request


@pytest.fixture
def htmx_request(rf):
    request = rf.get("/", HTTP_HX_REQUEST="true", HTTP_HX_TARGET="paging-area")
    request.htmx = HtmxDetails(request)
    return request


@pytest.fixture
def htmx_request_without_target(rf):
    request = rf.get("/", HTTP_HX_REQUEST="true", HTTP_HX_TARGET=None)
    request.htmx = HtmxDetails(request)
    return request


@pytest.fixture()
def comments_enabled():
    previous = appsettings.CAST_COMMENTS_ENABLED
    appsettings.CAST_COMMENTS_ENABLED = True
    yield appsettings.CAST_COMMENTS_ENABLED
    appsettings.CAST_COMMENTS_ENABLED = previous


@pytest.fixture()
def comments_not_enabled():
    previous = appsettings.CAST_COMMENTS_ENABLED
    appsettings.CAST_COMMENTS_ENABLED = False
    yield appsettings.CAST_COMMENTS_ENABLED
    appsettings.CAST_COMMENTS_ENABLED = previous


@pytest.fixture()
def comment(post, settings):
    comment_model = get_comments_model()
    instance = comment_model(content_object=post, site_id=settings.SITE_ID, title="foobar", comment="bar baz")
    instance.save()
    return instance


@pytest.fixture()
def comment_spam(post, settings):
    comment_model = get_comments_model()
    instance = comment_model(
        content_object=post, site_id=settings.SITE_ID, title="blub", comment="asdf bsdf", is_removed=True
    )
    instance.save()
    return instance


@pytest.fixture
def use_dummy_cache_backend(settings, mocker):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.dummy.DummyCache",
        }
    }
    # workaround for settings fixture is not working in Django 4.0 and pytest-django
    mocker.patch("django.core.cache.backends.locmem.LocMemCache.get", return_value=None)


@pytest.fixture()
def rf_request():
    return RequestFactory().get("/")


@pytest.fixture(autouse=True)
def isolated_page_link_cache():
    from cast.wagtail_hooks import PageLinkHandlerWithCache

    PageLinkHandlerWithCache.clear_cache()
    yield
    PageLinkHandlerWithCache.clear_cache()


@pytest.fixture
def scoped_editor_audio(site):
    """Synthetic audio selectable/editable only within one collection and owner."""
    from datetime import time, timedelta

    from django.core.files.base import ContentFile

    from tests.api.editor_posts_helpers import (
        grant_collection_permission,
        grant_wagtail_admin_access,
        page_permission_user,
    )

    actor = page_permission_user(codenames=("change_page",))
    grant_wagtail_admin_access(actor)
    root = Collection.get_first_root_node()
    allowed = root.add_child(instance=Collection(name="Allowed synthetic audio"))
    root.refresh_from_db()
    forbidden = root.add_child(instance=Collection(name="Forbidden synthetic audio"))
    for codename in ("choose_audio", "add_audio"):
        grant_collection_permission(actor, allowed, app_label="cast", codename=codename)
    audio = Audio(user=actor, collection=allowed, title="Synthetic audio", duration=timedelta(seconds=60))
    audio.m4a.save("synthetic.m4a", ContentFile(b"synthetic original audio"), save=False)
    audio.save(duration=False, cache_file_sizes=False)
    audio.tags.add("original")
    ChapterMark.objects.create(audio=audio, start=time(0), title="Original chapter")
    return actor, audio, forbidden


@pytest.fixture
def disk_image(db, tmp_path, image_1px, monkeypatch):
    storage = FileSystemStorage(location=str(tmp_path))
    monkeypatch.setattr(Image._meta.get_field("file"), "storage", storage)
    monkeypatch.setattr(Rendition._meta.get_field("file"), "storage", storage)
    collection = Collection.get_first_root_node() or Collection.add_root(instance=Collection(name="Root"))
    image = Image(title="Synthetic image", file=image_1px, collection=collection)
    image.save()
    return image


@pytest.fixture
def service(settings, tmp_path):
    """The conversion service, turned on for this site, with a backend that keeps tasks until the test runs them.

    ``service.run()`` runs what is queued now, and ``service.settle()`` goes on until nothing changes anymore.
    """
    from cast.conversion import look_after_jobs
    from cast.models import ConversionJob
    from tests.mediahelm_service import KEY, running_service

    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    dummy = {"BACKEND": "django_tasks.backends.dummy.DummyBackend", "ENQUEUE_ON_COMMIT": False}
    settings.TASKS = {**settings.TASKS, "service": dummy}
    settings.CAST_RENDITION_TASK_BACKEND = "service"
    backend = look_after_jobs.using(backend="service").get_backend()

    def run():
        due, backend.results = backend.results, []
        for result in due:
            with TestCase.captureOnCommitCallbacks(execute=True):
                result.task.func(*result.args, **result.kwargs)
        return due

    def settle(rounds=8):
        for _ in range(rounds):
            run()

    def wake():
        """Let the time pass that jobs rest after an error."""
        ConversionJob.objects.update(not_before=None)

    with running_service() as service:
        settings.CAST_MEDIAHELM_API_BASE = service.url + "/"
        settings.CAST_MEDIAHELM_API_KEY = KEY
        service.run, service.settle, service.wake, service.tasks = run, settle, wake, backend
        yield service
