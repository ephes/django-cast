"""Reusable database invalidation must reach each parallel worker."""

import sqlite3
from pathlib import Path

import pytest
from django.db import connection

from tests.conftest import _reusable_test_db_path, _test_db_is_set_up


@pytest.mark.parametrize("configured", ["test.sqlite3", "test.sqlite3_gw2"])
def test_worker_database_path(settings, monkeypatch, tmp_path, configured):
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": tmp_path / configured}}
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    assert _reusable_test_db_path() == tmp_path / "test.sqlite3_gw2"


def test_serial_database_path(settings, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "test.sqlite3"}}
    assert _reusable_test_db_path() == Path("test.sqlite3")


def test_worker_database_of_an_earlier_run_is_not_set_up(settings, monkeypatch, tmp_path):
    """Without a test that uses the database, the connection of a worker keeps the name without the suffix."""
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": tmp_path / "test.sqlite3"}}
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    worker_path = tmp_path / "test.sqlite3_gw2"
    monkeypatch.setitem(connection.settings_dict, "NAME", str(worker_path))
    assert not _test_db_is_set_up()

    with sqlite3.connect(worker_path) as con:
        con.execute("CREATE TABLE left_over (id integer)")
    con.close()
    assert _test_db_is_set_up()

    monkeypatch.setitem(connection.settings_dict, "NAME", str(tmp_path / "test.sqlite3"))
    assert not _test_db_is_set_up()


def test_database_that_is_no_file_counts_as_set_up(settings):
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "cast"}}
    assert _test_db_is_set_up()
