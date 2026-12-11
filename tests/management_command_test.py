from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, storages
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from wagtail.images.models import Image, Rendition

from cast.devdata import create_transcript
from cast.management.commands.media_backup import Command as MediaBackupCommand
from cast.management.commands.media_stale import Command as MediaStaleCommand
from cast.models import Audio, Contributor, Transcript, TranscriptGeneration, Video
from cast.models.contributors import ContributorVoiceReference
from cast.voxhelm import TranscriptGenerationResult, VoxhelmError
from tests.management_command_helpers import StubOverwriteStorage, storage_listing
from tests.preview_image_app.models import PreviewImage, PreviewRendition

from .factories import BlogFactory
from .multisite_helpers import create_site_root


def test_media_backup_without_storages(settings):
    settings.STORAGES = {}
    with pytest.raises(CommandError) as err:
        call_command("media_backup")
    assert str(err.value) == "production or backup storage not configured"


def _stub_styleguide_prefetch(mocker, *, default_theme="plain", available_themes=None):
    if available_themes is None:
        available_themes = [("plain", "Plain")]

    mocker.patch(
        "cast.management.commands.styleguide_prefetch.get_template_base_dir_choices",
        return_value=available_themes,
    )
    styleguide_data = object()
    build_styleguide_data = mocker.patch(
        "cast.management.commands.styleguide_prefetch._build_styleguide_data",
        return_value=styleguide_data,
    )
    render_styleguide_context = mocker.patch("cast.management.commands.styleguide_prefetch._styleguide_context")
    default_theme_mock = mocker.patch(
        "cast.management.commands.styleguide_prefetch._styleguide_default_theme",
        return_value=default_theme,
    )
    return styleguide_data, build_styleguide_data, render_styleguide_context, default_theme_mock


class StubStorage:
    def __init__(self) -> None:
        self._files: dict[str, BytesIO] = {}
        self._added: set[str] = set()

    def exists(self, path: str) -> bool:
        return path in self._files

    def was_added_by_backup(self, name: str) -> bool:
        return name in self._added

    def was_not_added_by_backup(self, name: str) -> bool:
        return name not in self._added

    def save(self, name: str, content: BytesIO) -> str:
        self.save_without_adding(name, content)
        self._added.add(name)
        return name

    def save_without_adding(self, name: str, content: BytesIO) -> None:
        self._files[name] = BytesIO(content.read())

    def delete(self, path: str) -> None:
        self._files.pop(path, None)

    def listdir(self, _path: str) -> tuple[list, dict[str, BytesIO]]:
        return [], self._files

    @contextmanager
    def open(self, name: str, _mode: str) -> Iterator[BytesIO]:
        try:
            yield BytesIO(self._files[name].getvalue())
        finally:
            pass


class StubProductionStorage:
    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.saved: list[str] = []

    def exists(self, path: str) -> bool:
        return path in self._files

    def delete(self, path: str) -> None:
        self.deleted.append(path)
        self._files.pop(path, None)

    def save(self, path: str, content: BytesIO) -> str:
        self.saved.append(path)
        self._files[path] = content.read()
        return path

    def add(self, path: str, content: bytes) -> None:
        self._files[path] = content

    @contextmanager
    def open(self, name: str, _mode: str) -> Iterator[BytesIO]:
        yield BytesIO(self._files[name])


class StubLocalStorage:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files

    def exists(self, path: str) -> bool:
        return path in self._files

    @contextmanager
    def open(self, name: str, _mode: str) -> Iterator[BytesIO]:
        yield BytesIO(self._files[name])


class StubWalkStorage:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self.deleted: list[str] = []

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        return storage_listing(self._files, path)

    def get_modified_time(self, path: str):
        return timezone.now() - timedelta(days=8)

    def get_created_time(self, path: str):
        raise NotImplementedError

    def size(self, path: str) -> int:
        return len(self._files[path])

    def delete(self, path: str) -> None:
        self.deleted.append(path)


@pytest.fixture
def stub_storages(settings):
    storage_stub = {"BACKEND": "tests.management_command_test.StubStorage"}
    settings.STORAGES = {"production": storage_stub, "backup": storage_stub}
    return storages


def test_media_backup_new_file_in_production(stub_storages):
    production, backup = stub_storages["production"], stub_storages["backup"]

    # given there's a new file added to production
    production.save_without_adding("foobar.jpg", BytesIO(b"foobar"))  # type: ignore

    # when we run the backup command
    call_command("media_backup")

    # then the file should have been added by the backup command
    assert backup.was_added_by_backup("foobar.jpg")  # type: ignore


def test_media_backup_existing_file_in_backup(stub_storages):
    production, backup = stub_storages["production"], stub_storages["backup"]

    # given there's a file in the backup
    production.save_without_adding("foobar.jpg", BytesIO(b"foobar"))  # type: ignore
    backup.save_without_adding("foobar.jpg", BytesIO(b"foobar"))  # type: ignore

    # when we run the backup method
    MediaBackupCommand().backup_media_files(production, backup)

    # then the file should not have been added by the backup command
    assert backup.was_not_added_by_backup("foobar.jpg")  # type: ignore


def patch_backup_storages(mocker, production, backup):
    mocker.patch(
        "cast.management.commands.media_backup.get_production_and_backup_storage",
        return_value=(production, backup),
    )


def test_media_backup_default_keeps_changed_backup_copy(mocker):
    # the default mode stays a cheap copy of missing paths
    production = StubOverwriteStorage({"video.mp4": b"new!", "added.mp4": b"added"})
    backup = StubOverwriteStorage({"video.mp4": b"old!"})
    patch_backup_storages(mocker, production, backup)
    output = StringIO()

    call_command("media_backup", stdout=output)

    assert backup._files == {"video.mp4": b"old!", "added.mp4": b"added"}
    assert "copied=1 refreshed=0 unchanged=1 errors=0" in output.getvalue()


def test_media_backup_refresh_changed_replaces_equal_length_changed_copy(mocker):
    # same path, same length, different bytes: size alone would call them identical
    production = StubOverwriteStorage({"video.mp4": b"new!", "same.mp4": b"same", "added.mp4": b"added"})
    backup = StubOverwriteStorage({"video.mp4": b"old!", "same.mp4": b"same"})
    patch_backup_storages(mocker, production, backup)
    output = StringIO()

    call_command("media_backup", refresh_changed=True, stdout=output)

    assert backup._files == {"video.mp4": b"new!", "same.mp4": b"same", "added.mp4": b"added"}
    # the unchanged object was compared but never rewritten
    assert "same.mp4" not in backup.saved
    assert backup.staged() == []
    assert "copied=1 refreshed=1 unchanged=1 errors=0" in output.getvalue()


def test_media_backup_refresh_changed_checks_target_generation_when_sizes_differ(mocker):
    production = StubOverwriteStorage({"video.mp4": b"longer than before"})
    backup = StubOverwriteStorage({"video.mp4": b"short"})
    patch_backup_storages(mocker, production, backup)

    call_command("media_backup", refresh_changed=True, stdout=StringIO())

    assert backup._files == {"video.mp4": b"longer than before"}
    # Publication checks the old target twice and verifies the final bytes.
    assert backup.opened.count("video.mp4") == 3


def test_media_backup_refresh_changed_compares_content_without_size_support(mocker):
    production = StubOverwriteStorage({"video.mp4": b"new!", "same.mp4": b"same"})
    backup = StubOverwriteStorage({"video.mp4": b"old!", "same.mp4": b"same"})
    mocker.patch.object(backup, "size", side_effect=NotImplementedError)
    patch_backup_storages(mocker, production, backup)
    output = StringIO()

    call_command("media_backup", refresh_changed=True, stdout=output)

    assert backup._files == {"video.mp4": b"new!", "same.mp4": b"same"}
    assert "copied=0 refreshed=1 unchanged=1 errors=0" in output.getvalue()


def test_media_backup_refresh_keeps_backup_copy_when_production_read_fails(mocker):
    production = StubOverwriteStorage({"bad.mp4": b"new bad", "good.mp4": b"new good"})
    backup = StubOverwriteStorage({"bad.mp4": b"old", "good.mp4": b"old"})
    patch_backup_storages(mocker, production, backup)
    original_save = backup.save

    def fail_while_staging_bad(name, content):
        if name.startswith("bad.mp4.django-cast-refresh-"):
            content.read(3)
            raise RuntimeError("connection reset")
        return original_save(name, content)

    mocker.patch.object(backup, "save", side_effect=fail_while_staging_bad)
    output = StringIO()
    error_output = StringIO()

    with pytest.raises(CommandError, match=r"1 path\(s\) could not be backed up") as err:
        call_command("media_backup", refresh_changed=True, stdout=output, stderr=error_output)

    assert err.value.returncode == 1
    # the previous backup bytes survive, and the later path was still refreshed
    assert backup._files == {"bad.mp4": b"old", "good.mp4": b"new good"}
    assert "error syncing bad.mp4: connection reset" in error_output.getvalue()
    assert "copied=0 refreshed=1 unchanged=0 errors=1" in output.getvalue()


def test_media_backup_refresh_removes_partial_staged_copy_when_staging_fails(mocker):
    # like FileSystemStorage: the object exists under the requested key before save() raises
    production = StubOverwriteStorage({"video.mp4": b"new!"})
    backup = StubOverwriteStorage({"video.mp4": b"old!"})
    patch_backup_storages(mocker, production, backup)

    def write_partial_object_then_fail(name, content):
        backup._files[name] = content.read(2)
        raise RuntimeError("connection reset")

    mocker.patch.object(backup, "save", side_effect=write_partial_object_then_fail)
    error_output = StringIO()

    with pytest.raises(CommandError):
        call_command("media_backup", refresh_changed=True, stdout=StringIO(), stderr=error_output)

    # no partial .tmp object is left for media_restore to copy into production
    assert backup._files == {"video.mp4": b"old!"}
    assert "error syncing video.mp4: connection reset" in error_output.getvalue()


def test_media_backup_refresh_counts_failed_existence_check_and_continues(mocker):
    production = StubOverwriteStorage({"bad.mp4": b"new bad", "good.mp4": b"new good", "added.mp4": b"added"})
    backup = StubOverwriteStorage({"bad.mp4": b"old", "good.mp4": b"old"})
    patch_backup_storages(mocker, production, backup)
    original_exists = backup.exists

    def fail_for_bad(path):
        if path == "bad.mp4":
            raise RuntimeError("service unavailable")
        return original_exists(path)

    mocker.patch.object(backup, "exists", side_effect=fail_for_bad)
    output = StringIO()
    error_output = StringIO()

    with pytest.raises(CommandError, match=r"1 path\(s\) could not be backed up"):
        call_command("media_backup", refresh_changed=True, stdout=output, stderr=error_output)

    assert backup._files == {"bad.mp4": b"old", "good.mp4": b"new good", "added.mp4": b"added"}
    assert "error syncing bad.mp4: service unavailable" in error_output.getvalue()
    assert "copied=1 refreshed=1 unchanged=0 errors=1" in output.getvalue()


def test_media_backup_default_mode_counts_each_existence_failure(mocker):
    production = StubOverwriteStorage({"bad.mp4": b"bad", "later.mp4": b"later"})
    backup = StubOverwriteStorage()
    patch_backup_storages(mocker, production, backup)
    mocker.patch.object(backup, "exists", side_effect=RuntimeError("service unavailable"))

    with pytest.raises(CommandError, match="2 path"):
        call_command("media_backup", stdout=StringIO(), stderr=StringIO())

    assert backup._files == {}


def test_media_backup_refresh_keeps_backup_copy_when_staged_copy_is_missing(mocker):
    production = StubOverwriteStorage({"video.mp4": b"new!"})
    backup = StubOverwriteStorage({"video.mp4": b"old!"})
    patch_backup_storages(mocker, production, backup)
    stage = "video.mp4.django-cast-refresh-" + "a" * 32 + ".tmp"
    mocker.patch("cast.management.commands.storage_backend.temporary_refresh_path", return_value=stage)
    mocker.patch.object(backup, "save", return_value=stage)
    error_output = StringIO()

    with pytest.raises(CommandError):
        call_command("media_backup", refresh_changed=True, stdout=StringIO(), stderr=error_output)

    assert backup._files == {"video.mp4": b"old!"}
    assert f"error syncing video.mp4: staged copy {stage} was not saved" in error_output.getvalue()


@pytest.mark.parametrize("generated_copy_exists", [True, False])
def test_media_backup_refresh_keeps_backup_copy_when_storage_does_not_overwrite(mocker, generated_copy_exists):
    production = StubOverwriteStorage({"video.mp4": b"new!"})
    backup = StubOverwriteStorage({"video.mp4": b"old!"})
    patch_backup_storages(mocker, production, backup)
    original_save = backup.save

    def save_under_generated_name(name, content):
        if name == "video.mp4":
            if generated_copy_exists:
                return original_save("video_1.mp4", content)
            return "video_1.mp4"
        return original_save(name, content)

    mocker.patch.object(backup, "save", side_effect=save_under_generated_name)
    error_output = StringIO()

    with pytest.raises(CommandError):
        call_command("media_backup", refresh_changed=True, stdout=StringIO(), stderr=error_output)

    [stage] = backup.staged()
    expected = {"video.mp4": b"old!", stage: b"new!"}
    if generated_copy_exists:
        expected["video_1.mp4"] = b"new!"
    assert backup._files == expected
    assert "storage returned video_1.mp4 instead of requested video.mp4" in error_output.getvalue()
    assert f"complete recovery copy retained at {stage}" in error_output.getvalue()


@pytest.mark.parametrize("refresh", [False, True])
def test_media_backup_counts_verified_publication_when_stage_delete_fails(mocker, refresh):
    path = "video.mp4"
    source = StubOverwriteStorage({path: b"new"})
    target = StubOverwriteStorage({path: b"old"} if refresh else {})
    patch_backup_storages(mocker, source, target)
    mocker.patch.object(target, "delete", side_effect=OSError("synthetic delete failure"))
    output, errors = StringIO(), StringIO()
    call_command("media_backup", refresh_changed=refresh, stdout=output, stderr=errors)

    (key,) = target.staged()
    assert target._files == {path: b"new", key: b"new"}
    assert f"copied={int(not refresh)} refreshed={int(refresh)} unchanged=0 errors=0" in output.getvalue()
    assert f"could not remove staged copy {key}" in errors.getvalue()
    output = StringIO()
    call_command("media_backup", refresh_changed=refresh, stdout=output)
    assert "copied=0 refreshed=0 unchanged=1 errors=0" in output.getvalue()
    assert target.saved == [key, path]


def test_sync_media_files_counts_refresh_errors_without_reporter():
    from cast.management.commands.storage_backend import sync_media_files

    production = StubOverwriteStorage({"video.mp4": b"new!"})
    backup = StubOverwriteStorage({"video.mp4": b"old!"})
    backup.save = Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    result = sync_media_files(production, backup, refresh_changed=True)  # type: ignore[arg-type]

    assert result.errors == 1
    assert backup._files == {"video.mp4": b"old!"}


def test_media_restore_never_overwrites_production(mocker):
    production = StubOverwriteStorage({"video.mp4": b"new!"})
    backup = StubOverwriteStorage({"video.mp4": b"old!", "lost.mp4": b"lost"})
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage",
        return_value=(production, backup),
    )

    call_command("media_restore")

    assert production._files == {"video.mp4": b"new!", "lost.mp4": b"lost"}


def test_media_replace_requires_explicit_confirmation(mocker):
    output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    with pytest.raises(CommandError, match="Use --yes"):
        call_command("media_replace", "foo.jpg", stdout=output)

    assert production.deleted == []
    assert production.saved == []
    assert "No files were changed" in output.getvalue()


def test_media_replace_dry_run_does_not_write(mocker):
    output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "foo.jpg", dry_run=True, stdout=output)

    assert production.deleted == []
    assert production.saved == []
    text = output.getvalue()
    assert "DRY RUN" in text
    assert "would replace: foo.jpg" in text
    assert "planned=1 replaced=0 skipped=0 errors=0" in text


def test_media_replace_yes_replaces_and_logs_summary(mocker):
    output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "foo.jpg", yes=True, stdout=output)

    assert "foo.jpg" not in production.deleted
    assert production.saved[-1] == "foo.jpg"
    assert production._files["foo.jpg"] == b"new"
    text = output.getvalue()
    assert "replaced: foo.jpg" in text
    assert "planned=1 replaced=1 skipped=0 errors=0" in text


def test_media_replace_summary_includes_skipped(mocker):
    output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({"ok.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "missing.jpg", "ok.jpg", dry_run=True, stdout=output)

    text = output.getvalue()
    assert "skipped (not found locally): missing.jpg" in text
    assert "would replace: ok.jpg" in text
    assert "planned=1 replaced=0 skipped=1 errors=0" in text


def test_media_replace_yes_saves_when_target_is_missing_in_production(mocker):
    output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "foo.jpg", yes=True, stdout=output)

    assert production.saved[-1] == "foo.jpg"
    assert production._files["foo.jpg"] == b"new"


@pytest.mark.parametrize("existing", [False, True])
def test_media_replace_accepts_normalized_filesystem_receipt(mocker, tmp_path, existing):
    local_path = tmp_path / "local"
    local_path.mkdir()
    (local_path / "foo.jpg").write_bytes(b"replacement")
    local = FileSystemStorage(location=local_path)
    production_path = tmp_path / "production"
    production = FileSystemStorage(location=production_path, allow_overwrite=True)
    if existing:
        production_path.mkdir()
        (production_path / "foo.jpg").write_bytes(b"old")
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(production, object())
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "./foo.jpg", yes=True, stdout=StringIO(), stderr=StringIO())

    assert (production_path / "foo.jpg").read_bytes() == b"replacement"
    assert sorted(path.name for path in production_path.iterdir()) == ["foo.jpg"]


def test_media_replace_without_yes_and_only_missing_paths_does_not_error(mocker):
    output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "missing.jpg", stdout=output)

    text = output.getvalue()
    assert "Use --yes" not in text
    assert "planned=0 replaced=0 skipped=1 errors=0" in text


@pytest.mark.django_db
def test_media_stale_get_models_paths_includes_all_managed_media(audio, video):
    transcript = create_transcript(
        audio=audio,
        podlove={"transcripts": []},
        vtt="WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n",
        dote={"lines": []},
    )
    transcript.speakers.save("test.speakers.json", ContentFile(b'{"segments": []}'), save=True)
    contributor = Contributor.objects.create(display_name="Johannes", slug="johannes-stale")
    voice_reference = ContributorVoiceReference.objects.create(
        contributor=contributor,
        clip=ContentFile(b"RIFF....WAVEfmt ", name="voice.wav"),
    )
    paths = MediaStaleCommand().get_models_paths()

    assert audio.m4a.name in paths
    assert transcript.podlove.name in paths
    assert transcript.vtt.name in paths
    assert transcript.dote.name in paths
    assert transcript.speakers.name in paths
    assert voice_reference.clip.name in paths
    assert video.original.name in paths


@pytest.mark.django_db
def test_media_stale_projects_only_audio_file_columns(audio):
    stored_keys = {"cast_audio/é : episode.m4a", "cast_audio/episode.mp3"}
    Audio.objects.filter(pk=audio.pk).update(
        data={"payload": "x" * 100_000},
        m4a="cast_audio/é : episode.m4a",
        mp3="cast_audio/episode.mp3",
        oga=None,
        opus="",
    )

    with CaptureQueriesContext(connection) as queries:
        paths = MediaStaleCommand.get_cast_file_field_paths()

    assert stored_keys <= paths
    assert "" not in paths
    quote = connection.ops.quote_name
    table = quote(Audio._meta.db_table)
    audio_queries = [query["sql"] for query in queries if f" FROM {table}" in query["sql"]]
    assert len(audio_queries) == 1
    selection, _, _ = audio_queries[0].partition(f" FROM {table}")
    # PostgreSQL wraps iterator() queries in "DECLARE ... CURSOR FOR SELECT ...".
    _, _, columns = selection.rpartition("SELECT ")
    assert {column.split(" AS ", 1)[0] for column in columns.split(", ")} == {
        f"{table}.{quote(name)}" for name in ("m4a", "mp3", "oga", "opus")
    }


@pytest.mark.django_db
@pytest.mark.parametrize("image_count", [1, 4])
def test_media_stale_get_image_paths_uses_two_queries(image, image_count, django_assert_max_num_queries):
    expected = {image.file.name, image.get_rendition("fill-1x1").file.name}
    for index in range(1, image_count):
        original = f"original_images/test-{index}.jpg"
        thumbnail = f"images/test-{index}.jpg"
        extra = Image.objects.create(title="Test", file=original, width=1, height=1, collection=image.collection)
        extra.renditions.create(filter_spec="fill-1x1", file=thumbnail, width=1, height=1)
        expected.update((original, thumbnail))
    if image_count > 1:
        bare = Image.objects.create(title="No renditions", file="original_images/bare.jpg", width=1, height=1)
        expected.add(bare.file.name)

    with django_assert_max_num_queries(2):
        paths = MediaStaleCommand.get_image_paths()

    assert expected <= paths


@pytest.mark.django_db
def test_media_stale_preview_keeps_shared_and_distinct_image_paths(image, mocker, capsys):
    thumbnail = image.get_rendition("fill-1x1").file.name
    image.renditions.create(filter_spec="original", file=image.file.name, width=1, height=1)
    orphan = "images/orphan.jpg"
    storage = StubWalkStorage({image.file.name: b"original", thumbnail: b"thumbnail", orphan: b"orphan"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )

    call_command("media_stale")

    output = capsys.readouterr().out
    assert image.file.name not in output
    assert thumbnail not in output
    assert orphan in output
    assert "candidates=1 deleted=0" in output
    assert storage.deleted == []


@pytest.mark.django_db
def test_media_stale_handle_reports_and_deletes_managed_stale_files(mocker, capsys):
    recent = "cast_audio/recent.mp3"
    unknown = "cast_audio/unknown.mp3"
    production = StubWalkStorage(
        {
            "cast_audio/keep.mp3": b"keep",
            "cast_audio/stale.mp3": b"stale",
            "unrelated/stale.jpg": b"outside",
            recent: b"new",
            unknown: b"unknown age",
        }
    )
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value={"cast_audio/keep.mp3"})

    old_time = timezone.now() - timedelta(days=8)
    modified_times = {recent: timezone.now(), unknown: None}
    mocker.patch.object(production, "get_modified_time", side_effect=lambda path: modified_times.get(path, old_time))
    size = mocker.spy(production, "size")

    call_command("media_stale", delete=True)

    size.assert_called_once_with("cast_audio/stale.mp3")

    assert production.deleted == ["cast_audio/stale.mp3"]
    text = capsys.readouterr().out
    assert "stale production" in text
    assert "cast_audio/stale.mp3" in text
    assert "unrelated/stale.jpg" not in text


def test_media_stale_handle_without_delete_keeps_stale_files(mocker):
    production = StubWalkStorage({"cast_audio/stale.mp3": b"stale"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())

    call_command("media_stale")

    assert production.deleted == []


def test_media_stale_handle_ignores_unmanaged_files(mocker, capsys):
    production = StubWalkStorage({"unrelated/stale.jpg": b"stale"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())

    call_command("media_stale", delete=True)

    assert production.deleted == []
    assert "unrelated/stale.jpg" not in capsys.readouterr().out


@pytest.mark.parametrize("use_keyword", [False, True])
def test_media_stale_rejects_unknown_prefix_before_storage_access(mocker, use_keyword):
    resolve = mocker.patch("cast.management.commands.media_stale.get_production_and_backup_storage")
    with pytest.raises(CommandError, match="cast_videos_old"):
        if use_keyword:
            call_command("media_stale", prefix="cast_videos_old", delete=True)
        else:
            call_command("media_stale", "--prefix", "cast_videos_old", "--delete")
    resolve.assert_not_called()


def test_media_stale_parser_registers_delete_flag():
    parser = MediaStaleCommand().create_parser("manage.py", "media_stale")
    option_strings = {option for action in parser._actions for option in action.option_strings}
    assert "--delete" in option_strings


@pytest.mark.django_db
def test_sync_renditions_rejects_ambiguous_blog_slug(user):
    _site1, site1_root = create_site_root(
        owner=user, hostname="sync-site1.local", slug="sync-site1-root", title="Sync Site 1"
    )
    _site2, site2_root = create_site_root(
        owner=user, hostname="sync-site2.local", slug="sync-site2-root", title="Sync Site 2"
    )
    BlogFactory(owner=user, title="Blog 1", slug="shared-sync-blog", parent=site1_root)
    BlogFactory(owner=user, title="Blog 2", slug="shared-sync-blog", parent=site2_root)

    with pytest.raises(CommandError, match="Multiple blogs found"):
        call_command("sync_renditions", blog_slug="shared-sync-blog")


@pytest.mark.django_db
def test_sync_renditions_rejects_missing_blog_slug():
    with pytest.raises(CommandError, match="No blog found"):
        call_command("sync_renditions", blog_slug="missing-blog")


@pytest.mark.django_db
@pytest.mark.parametrize("selector", ["post_slug", "blog_slug", None])
def test_sync_renditions_repairs_and_retires_counterpart_for_selected_posts(mocker, blog, post, disk_image, selector):
    post.images.add(disk_image)
    old = disk_image.get_rendition("width-1")
    spec = "width-1|srgb"
    plan = mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=({old.pk}, {disk_image.pk: {spec}}),
    )
    options = {} if selector is None else {selector: post.slug if selector == "post_slug" else blog.slug}
    call_command("sync_renditions", **options)

    plan.assert_called_once()
    assert not disk_image.renditions.filter(pk=old.pk).exists()
    new = disk_image.renditions.get(filter_spec=spec)
    assert new.file.storage.exists(new.file.name)


def test_media_replace_dry_run_with_yes_warns_and_does_not_write(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command("media_replace", "foo.jpg", dry_run=True, yes=True, stdout=output, stderr=error_output)

    assert production.deleted == []
    assert production.saved == []
    assert "--yes is ignored in dry-run mode" in error_output.getvalue()


def test_media_replace_dry_run_with_yes_warns_once_for_multiple_files(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    production.add("bar.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new", "bar.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)

    call_command(
        "media_replace",
        "foo.jpg",
        "bar.jpg",
        dry_run=True,
        yes=True,
        stdout=output,
        stderr=error_output,
    )

    assert error_output.getvalue().count("--yes is ignored in dry-run mode") == 1


def test_media_replace_logs_error_and_summary_when_save_fails(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    mocker.patch.object(production, "save", side_effect=RuntimeError("boom"))

    with pytest.raises(CommandError, match=r"1 of 1 replacement\(s\) failed"):
        call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=error_output)

    assert "error replacing foo.jpg: boom" in error_output.getvalue()
    assert "planned=1 replaced=0 skipped=0 errors=1" in output.getvalue()


def test_media_replace_continues_after_failure_and_exits_nonzero(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    production.add("bad.jpg", b"old bad")
    production.add("good.jpg", b"old good")
    local = StubLocalStorage({"bad.jpg": b"new bad", "good.jpg": b"new good"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_save = production.save

    def fail_final_save_of_bad(path, content):
        if path == "bad.jpg":
            production.add(path, content.read(3))
            raise RuntimeError("boom")
        return original_save(path, content)

    mocker.patch.object(production, "save", side_effect=fail_final_save_of_bad)

    with pytest.raises(CommandError, match=r"1 of 2 replacement\(s\) failed") as err:
        call_command("media_replace", "bad.jpg", "good.jpg", yes=True, stdout=output, stderr=error_output)

    # the failure is reported through the exit status, not swallowed
    assert err.value.returncode == 1
    # the independent replacement after the failure was still attempted and succeeded
    bad_stage, good_stage, _ = production.saved
    assert production._files == {"bad.jpg": b"new", "good.jpg": b"new good", bad_stage: b"new bad"}
    assert production.deleted == [good_stage]
    assert f"complete recovery copy retained at {bad_stage}" in error_output.getvalue()
    assert "error replacing bad.jpg: boom" in error_output.getvalue()
    assert "replaced: good.jpg" in output.getvalue()
    assert "planned=2 replaced=1 skipped=0 errors=1" in output.getvalue()


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_media_replace_retains_stage_when_final_reader_closes_with_error(mocker, failure):
    path = "foo.jpg"
    production = StubProductionStorage()
    production.add(path, b"old")
    local = StubLocalStorage({path: b"replacement"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(production, object())
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_open = production.open

    @contextmanager
    def open_file(name, mode):
        with original_open(name, mode) as stream:
            yield stream
        if production.saved[-1] == path:
            raise failure("close failed")

    mocker.patch.object(production, "open", side_effect=open_file)
    errors = StringIO()
    expected = KeyboardInterrupt if failure is KeyboardInterrupt else CommandError
    with pytest.raises(expected):
        call_command("media_replace", path, yes=True, stdout=StringIO(), stderr=errors)

    stage = production.saved[0]
    assert production._files[stage] == b"replacement"
    assert f"complete recovery copy retained at {stage}" in errors.getvalue()


def test_media_replace_errors_when_staged_replacement_is_missing(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    stage = "foo.jpg.django-cast-refresh-" + "a" * 32 + ".tmp"
    mocker.patch("cast.management.commands.media_replace.temporary_refresh_path", return_value=stage)
    mocker.patch.object(production, "save", return_value=stage)

    with pytest.raises(CommandError, match=r"1 of 1 replacement\(s\) failed"):
        call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=error_output)

    assert f"error replacing foo.jpg: staged replacement {stage} was not saved" in error_output.getvalue()
    assert "planned=1 replaced=0 skipped=0 errors=1" in output.getvalue()


@pytest.mark.parametrize("failure", ["final truncation", "final unreadable", "stage truncation", "non-reserved stage"])
def test_media_replace_verifies_staged_and_published_bytes(mocker, failure):
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"replacement"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_save = production.save
    original_open = production.open

    def save(path, content):
        if path != "foo.jpg" and failure == "non-reserved stage":
            return original_save("unexpected.tmp", content)
        if (path == "foo.jpg" and failure == "final truncation") or (
            path != "foo.jpg" and failure == "stage truncation"
        ):
            return original_save(path, BytesIO(content.read(3)))
        return original_save(path, content)

    def open_file(path, mode):
        if path == "foo.jpg" and failure == "final unreadable":
            raise OSError("read failed")
        return original_open(path, mode)

    mocker.patch.object(production, "save", side_effect=save)
    mocker.patch.object(production, "open", side_effect=open_file)
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match=r"1 of 1 replacement"):
        call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=errors)

    stage = production.saved[0]
    if failure == "non-reserved stage":
        assert "storage returned unowned staging key unexpected.tmp" in errors.getvalue()
        assert production._files == {"foo.jpg": b"old", "unexpected.tmp": b"replacement"}
    elif failure == "stage truncation":
        assert "failed content verification" in errors.getvalue()
        assert production._files == {"foo.jpg": b"old"}
    else:
        assert "failed content verification" in errors.getvalue() or "read failed" in errors.getvalue()
        assert f"complete recovery copy retained at {stage}" in errors.getvalue()
        assert production._files[stage] == b"replacement"
    assert "planned=1 replaced=0 skipped=0 errors=1" in output.getvalue()


def test_media_replace_keeps_existing_file_when_final_save_fails(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    production.add("foo.jpg", b"old")
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_save = production.save

    def fail_final_save(path, content):
        if path == "foo.jpg":
            raise RuntimeError("boom")
        return original_save(path, content)

    mocker.patch.object(production, "save", side_effect=fail_final_save)

    with pytest.raises(CommandError, match=r"1 of 1 replacement\(s\) failed"):
        call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=error_output)

    assert production._files["foo.jpg"] == b"old"
    assert "foo.jpg" not in production.deleted
    assert "error replacing foo.jpg: boom" in error_output.getvalue()


@pytest.mark.parametrize("initial", ["existing", "missing", "racing"])
def test_media_replace_reports_renamed_publication_and_keeps_recovery_copy(mocker, initial):
    production = StubProductionStorage()
    local = StubLocalStorage({"foo.jpg": b"new"})
    if initial == "existing":
        production.add("foo.jpg", b"old")
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(production, object())
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_save = production.save

    def save(name, content):
        if name == "foo.jpg":
            if initial == "racing":
                production.add(name, b"concurrent writer")
            return original_save("foo_1.jpg", content)
        return original_save(name, content)

    mocker.patch.object(production, "save", side_effect=save)
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError) as exc:
        call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=errors)

    assert exc.value.returncode == 1
    stage = production.saved[0]
    expected = {"foo_1.jpg": b"new", stage: b"new"}
    if initial != "missing":
        expected["foo.jpg"] = b"old" if initial == "existing" else b"concurrent writer"
    assert production._files == expected
    assert "storage returned foo_1.jpg for requested target foo.jpg" in errors.getvalue()
    assert f"complete recovery copy retained at {stage}" in errors.getvalue()
    assert "planned=1 replaced=0 skipped=0 errors=1" in output.getvalue()


@pytest.mark.parametrize("command", ["media_backup", "media_restore"])
def test_media_sync_skips_explicit_replacement_stages(mocker, command):
    path = "video.mp4"
    source = StubOverwriteStorage({path: b"old"})
    local = StubLocalStorage({path: b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(source, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    mocker.patch.object(source, "delete", side_effect=OSError("stage cleanup interrupted"))
    call_command("media_replace", path, yes=True, stdout=StringIO(), stderr=StringIO())
    stage = source.saved[0]

    legacy_stage = f"{path}.django-cast-replace-{'a' * 32}_abc123.tmp"
    neighbor = f"{path}.django-cast-replace-example.tmp"
    source._files.update({legacy_stage: b"legacy stage", neighbor: b"ordinary file"})
    target = StubOverwriteStorage({path: b"new", neighbor: b"ordinary file"})
    storages_pair = (source, target) if command == "media_backup" else (target, source)
    mocker.patch(
        f"cast.management.commands.{command}.get_production_and_backup_storage",
        return_value=storages_pair,
    )

    output, errors = StringIO(), StringIO()
    call_command(command, stdout=output, stderr=errors)

    assert target.saved == []
    assert "copied=0 refreshed=0 unchanged=2 errors=0" in output.getvalue()
    for staging_key in (stage, legacy_stage):
        assert f"skipped reserved media staging key {staging_key}" in errors.getvalue()
    assert stage.startswith(f"{path}.django-cast-refresh-")


def test_media_replace_warns_when_staged_replacement_cleanup_fails(mocker):
    output = StringIO()
    error_output = StringIO()
    production = StubProductionStorage()
    local = StubLocalStorage({"foo.jpg": b"new"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage",
        return_value=(production, object()),
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    original_delete = production.delete

    def fail_staged_delete(path):
        if ".django-cast-refresh-" in path:
            raise RuntimeError("cleanup failed")
        original_delete(path)

    mocker.patch.object(production, "delete", side_effect=fail_staged_delete)

    call_command("media_replace", "foo.jpg", yes=True, stdout=output, stderr=error_output)

    assert "replaced: foo.jpg" in output.getvalue()
    assert "warning: could not remove staged replacement" in error_output.getvalue()
    assert "cleanup failed" in error_output.getvalue()


def _stub_videos(mocker, videos):
    manager = mocker.Mock()
    queryset = manager.using.return_value.order_by.return_value
    queryset.aggregate.return_value = {"last_pk": videos[-1].pk if videos else None, "total": len(videos)}
    if videos:
        mocker.patch("cast.management.commands.recalc_video_posters._video_pages", return_value=iter(videos))
    mocker.patch("cast.management.commands.recalc_video_posters.Video.objects", manager)
    mocker.patch("cast.management.commands.recalc_video_posters.track", side_effect=lambda iterable, **_: iterable)


def test_recalc_video_posters_continues_after_error_and_exits_nonzero(mocker):
    output = StringIO()
    error_output = StringIO()
    first = Mock(pk=1)
    first.publish_missing_poster.side_effect = RuntimeError("boom")
    second = Mock(pk=2)
    third = Mock(pk=3)
    third.publish_missing_poster.side_effect = RuntimeError("cannot save")
    _stub_videos(mocker, [first, second, third])

    with pytest.raises(CommandError, match="^2 of 3 video posters could not be recalculated$"):
        call_command("recalc_video_posters", stdout=output, stderr=error_output)

    # Every video was attempted; the healthy one was saved despite the failures around it.
    first.publish_missing_poster.assert_called_once_with()
    first.save.assert_not_called()
    second.publish_missing_poster.assert_called_once_with()
    second.save.assert_not_called()
    third.publish_missing_poster.assert_called_once_with()
    assert "error recalculating poster for video 1: generation/publication failed" in error_output.getvalue()
    assert "error recalculating poster for video 3: generation/publication failed" in error_output.getvalue()
    # The summary is still printed before the command fails.
    assert "processed=3 errors=2" in output.getvalue()


def test_recalc_video_posters_succeeds_when_every_poster_was_recalculated(mocker):
    output = StringIO()
    error_output = StringIO()
    videos = [Mock(pk=1), Mock(pk=2)]
    _stub_videos(mocker, videos)

    call_command("recalc_video_posters", stdout=output, stderr=error_output)

    for video in videos:
        video.publish_missing_poster.assert_called_once_with()
    assert "processed=2 errors=0" in output.getvalue()
    assert error_output.getvalue() == ""


@pytest.mark.django_db
def test_recalc_video_posters_reports_real_poster_generation_failures(mocker):
    """Through the real ``Video.create_poster``: it logs and swallows failures for uploads."""
    from cast.models import Video

    output = StringIO()
    error_output = StringIO()
    failing = Video(pk=1)
    without_dimensions = Video(pk=2)
    healthy = Video(pk=3)
    existing = Video(pk=4, poster="cast_videos/poster/existing.jpg")
    not_wanted = Video(pk=5)
    not_wanted.calc_poster = False

    def create(video):
        if video is failing:
            raise RuntimeError("ffmpeg exited with 1")
        if video is healthy:
            video.poster = "cast_videos/poster/new.jpg"
        # without_dimensions: _create_poster returns without a poster

    mocker.patch.object(Video, "_create_poster", autospec=True, side_effect=create)
    save = mocker.patch.object(Video, "save", autospec=True)
    _stub_videos(mocker, [failing, without_dimensions, healthy, existing, not_wanted])

    with pytest.raises(CommandError, match="^2 of 5 video posters could not be recalculated$"):
        call_command("recalc_video_posters", stdout=output, stderr=error_output)

    assert "error recalculating poster for video 1: generation/publication failed" in error_output.getvalue()
    assert "error recalculating poster for video 2: generation/publication failed" in error_output.getvalue()
    save.assert_not_called()
    assert "processed=5 errors=2" in output.getvalue()


@pytest.mark.django_db
def test_video_create_poster_only_raises_on_request(mocker):
    from cast.models import Video

    mocker.patch.object(Video, "_create_poster", side_effect=RuntimeError("ffmpeg exited with 1"))

    Video().create_poster()  # uploads keep working without a poster
    with pytest.raises(RuntimeError, match="ffmpeg exited with 1"):
        Video().create_poster(raise_errors=True)


def test_recalc_video_posters_reports_zero_processed(mocker):
    output = StringIO()
    _stub_videos(mocker, [])

    call_command("recalc_video_posters", stdout=output)

    assert "processed=0 errors=0" in output.getvalue()


def test_styleguide_prefetch_command(settings, mocker):
    styleguide_data, build_styleguide_data, render_styleguide_context, _default_theme = _stub_styleguide_prefetch(
        mocker
    )

    call_command("styleguide_prefetch", theme="plain")
    request = build_styleguide_data.call_args.args[0]
    assert request.path == "/cast/styleguide/"
    render_styleguide_context.assert_called_once_with(styleguide_data, request, "plain", ensure_renditions=None)


def test_styleguide_prefetch_command_default_theme(settings, mocker):
    styleguide_data, build_styleguide_data, render_styleguide_context, default_theme = _stub_styleguide_prefetch(
        mocker
    )

    call_command("styleguide_prefetch")
    request = build_styleguide_data.call_args.args[0]
    default_theme.assert_called_once_with()
    render_styleguide_context.assert_called_once_with(styleguide_data, request, "plain", ensure_renditions=None)


def test_styleguide_prefetch_command_invalid_theme(settings, mocker):
    mocker.patch(
        "cast.management.commands.styleguide_prefetch.get_template_base_dir_choices",
        return_value=[("plain", "Plain")],
    )
    with pytest.raises(CommandError):
        call_command("styleguide_prefetch", theme="not-a-theme")


@pytest.mark.parametrize("failing", ["build", "render"])
def test_styleguide_prefetch_failure_keeps_rendition_policy_local(settings, mocker, failing):
    settings.CAST_STYLEGUIDE_GENERATE_RENDITIONS = False
    styleguide_data, build_styleguide_data, render_styleguide_context, _default_theme = _stub_styleguide_prefetch(
        mocker
    )
    failing_mock = build_styleguide_data if failing == "build" else render_styleguide_context

    def fail(*args, **kwargs):
        assert settings.CAST_STYLEGUIDE_GENERATE_RENDITIONS is False
        raise RuntimeError("synthetic prefetch failure")

    failing_mock.side_effect = fail
    with pytest.raises(RuntimeError, match="synthetic prefetch failure"):
        call_command("styleguide_prefetch", theme="plain", with_renditions=True)

    failing_mock.side_effect = None
    render_styleguide_context.reset_mock()
    call_command("styleguide_prefetch", theme="plain")
    request = build_styleguide_data.call_args.args[0]
    render_styleguide_context.assert_called_once_with(styleguide_data, request, "plain", ensure_renditions=None)
    assert settings.CAST_STYLEGUIDE_GENERATE_RENDITIONS is False


def test_generate_transcripts_requires_targets():
    with pytest.raises(CommandError, match="Provide at least one --episode-id or --audio-id"):
        call_command("generate_transcripts")


def test_generate_transcripts_rejects_unknown_episode_id(mocker):
    queryset = mocker.Mock()
    queryset.select_related.return_value = queryset
    queryset.order_by.return_value = []
    mocker.patch("cast.management.commands.generate_transcripts.Episode.objects.filter", return_value=queryset)

    with pytest.raises(CommandError, match="Unknown episode id"):
        call_command("generate_transcripts", "--episode-id", "7")


@pytest.mark.django_db
def test_generate_transcripts_rejects_unknown_audio_id():
    with pytest.raises(CommandError, match="Unknown audio id"):
        call_command("generate_transcripts", "--audio-id", "999999")


@pytest.mark.django_db
def test_generate_transcripts_rejects_episode_without_audio(mocker):
    queryset = mocker.Mock()
    queryset.select_related.return_value = queryset
    queryset.order_by.return_value = [SimpleNamespace(pk=1, podcast_audio_id=None)]
    mocker.patch("cast.management.commands.generate_transcripts.Episode.objects.filter", return_value=queryset)

    with pytest.raises(CommandError, match="has no podcast audio"):
        call_command("generate_transcripts", "--episode-id", "1")


@pytest.mark.django_db
@pytest.mark.parametrize("option", ["--episode-id", "--audio-id"])
def test_generate_transcripts_dry_run_rejects_unknown_target(mocker, audio, option):
    service = mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService")
    output = StringIO()
    with pytest.raises(CommandError, match="Unknown .* id"):
        call_command("generate_transcripts", "--audio-id", str(audio.pk), option, "999999", "--dry-run", stdout=output)
    assert output.getvalue() == ""
    service.assert_not_called()


@pytest.mark.django_db(databases=["default", "migration_other"])
@pytest.mark.parametrize(
    ("complete", "active", "force", "expected"),
    [
        (False, False, False, "would start"),
        (True, False, False, "complete"),
        (True, False, True, "would start"),
        (False, True, False, "active"),
        (True, True, False, "complete"),
        (True, True, True, "active"),
    ],
)
def test_generate_transcripts_dry_run(mocker, settings, episode, audio, complete, active, force, expected):
    if complete:
        create_transcript(
            audio=audio, podlove={"transcripts": [{"text": "test"}]}, vtt="WEBVTT", dote={"lines": [{"text": "test"}]}
        )
    if active:
        TranscriptGeneration.objects.create(audio=audio, task_ref="existing")
    before = list(TranscriptGeneration.objects.values())
    # A replica without the claim or artifacts must not decide the preview.
    router = mocker.Mock()
    router.db_for_read.side_effect = lambda model, **hints: (
        "migration_other" if model in (Transcript, TranscriptGeneration) else "default"
    )
    settings.DATABASE_ROUTERS = [router]
    service = mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService")
    output = StringIO()

    call_command(
        "generate_transcripts",
        "--dry-run",
        "--episode-id",
        str(episode.pk),
        "--audio-id",
        str(audio.pk),
        force=force,
        stdout=output,
    )

    assert output.getvalue().splitlines() == [f"{expected} audio={audio.pk}"]
    assert list(TranscriptGeneration.objects.using("default").values()) == before
    service.assert_not_called()


@pytest.mark.django_db
def test_generate_transcripts_skips_complete_transcript(mocker, audio):
    create_transcript(
        audio=audio,
        podlove={"transcripts": [{"text": "existing"}]},
        vtt="WEBVTT\n\n00:00:00.000 --> 00:00:00.500\nexisting\n",
        dote={
            "lines": [
                {
                    "startTime": "00:00:00,000",
                    "endTime": "00:00:00,500",
                    "speakerDesignation": "",
                    "text": "existing",
                }
            ]
        },
    )
    from cast.voxhelm import VoxhelmTranscriptService

    service = VoxhelmTranscriptService(client=mocker.Mock())
    mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService", return_value=service)
    submit = mocker.spy(service, "submit_for_audio")
    output = StringIO()

    call_command("generate_transcripts", "--audio-id", str(audio.pk), stdout=output)

    assert "skipped audio=" in output.getvalue()
    assert "processed=1 created=0 updated=0 skipped=1 errors=0" in output.getvalue()
    submit.assert_not_called()


@pytest.mark.django_db
def test_generate_transcripts_does_not_skip_empty_transcript(mocker, audio):
    transcript = create_transcript(
        audio=audio,
        podlove={"transcripts": []},
        vtt="WEBVTT\n\n",
        dote={"lines": []},
    )
    service = mocker.Mock()
    service.generate_for_audio.return_value = TranscriptGenerationResult(
        transcript=transcript,
        created=False,
        job_id="job-789",
        source_url="https://media.example.com/episode.m4a",
    )
    mocker.patch(
        "cast.management.commands.generate_transcripts.VoxhelmTranscriptService",
        return_value=service,
    )
    output = StringIO()

    call_command("generate_transcripts", "--audio-id", str(audio.pk), stdout=output)

    assert "skipped audio=" not in output.getvalue()
    assert "updated audio=" in output.getvalue()
    service.generate_for_audio.assert_called_once_with(
        audio, task_ref=f"cast-audio-{audio.pk}", episode=None, skip_complete=True
    )


@pytest.mark.django_db
def test_generate_transcripts_reports_service_warnings(mocker, audio):
    service = mocker.Mock()
    service.generate_for_audio.return_value = TranscriptGenerationResult(
        transcript=create_transcript(audio=audio),
        created=False,
        job_id="job-123",
        source_url="https://media.example.com/episode.m4a",
        warnings=("no voice references were sent",),
    )
    mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService", return_value=service)
    output, errors = StringIO(), StringIO()

    call_command("generate_transcripts", "--audio-id", str(audio.pk), "--force", stdout=output, stderr=errors)

    assert f"warning audio={audio.pk}: no voice references were sent" in errors.getvalue()
    assert "processed=1 created=0 updated=1 skipped=0 errors=0" in output.getvalue()


@pytest.mark.django_db
def test_generate_transcripts_calls_service_for_episode(mocker, audio):
    transcript = create_transcript(audio=audio)
    queryset = mocker.Mock()
    queryset.select_related.return_value = queryset
    episode = SimpleNamespace(pk=7, podcast_audio_id=audio.pk, podcast_audio=audio)
    queryset.order_by.return_value = [episode]
    mocker.patch("cast.management.commands.generate_transcripts.Episode.objects.filter", return_value=queryset)
    service = mocker.Mock()
    service.generate_for_audio.return_value = TranscriptGenerationResult(
        transcript=transcript,
        created=True,
        job_id="job-123",
        source_url="https://media.example.com/episode.m4a",
    )
    service_cls = mocker.patch(
        "cast.management.commands.generate_transcripts.VoxhelmTranscriptService",
        return_value=service,
    )
    output = StringIO()

    call_command("generate_transcripts", "--episode-id", "7", stdout=output)

    assert "created audio=" in output.getvalue()
    assert "job=job-123" in output.getvalue()
    assert "processed=1 created=1 updated=0 skipped=0 errors=0" in output.getvalue()
    service_cls.assert_called_once_with()
    service.generate_for_audio.assert_called_once()
    called_audio = service.generate_for_audio.call_args.args[0]
    assert called_audio.pk == audio.pk
    assert service.generate_for_audio.call_args.kwargs["episode"] == episode


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
def test_generate_transcripts_rejects_conflicting_episode_contexts(
    mocker, episode, podcast_episode_with_same_audio, audio, dry_run
):
    other_episode = podcast_episode_with_same_audio
    service = mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService")
    message = rf"Audio {audio.pk} is shared by selected episodes {episode.pk} and {other_episode.pk}"

    with pytest.raises(CommandError, match=message):
        call_command(
            "generate_transcripts",
            "--episode-id",
            str(episode.pk),
            "--episode-id",
            str(other_episode.pk),
            dry_run=dry_run,
        )

    service.assert_not_called()


@pytest.mark.django_db
def test_generate_transcripts_deduplicates_repeated_episode_id(mocker, episode, audio):
    service = mocker.patch("cast.management.commands.generate_transcripts.VoxhelmTranscriptService").return_value
    episode_id = str(episode.pk)

    call_command("generate_transcripts", "--episode-id", episode_id, "--episode-id", episode_id, stdout=StringIO())

    service.generate_for_audio.assert_called_once_with(
        audio, task_ref=f"cast-audio-{audio.pk}", episode=episode, skip_complete=True
    )


@pytest.mark.django_db
def test_generate_transcripts_force_updates_and_uses_unique_task_ref(mocker, audio):
    transcript = create_transcript(audio=audio)
    service = mocker.Mock()
    service.generate_for_audio.return_value = TranscriptGenerationResult(
        transcript=transcript,
        created=False,
        job_id="job-456",
        source_url="https://media.example.com/episode.m4a",
    )
    mocker.patch(
        "cast.management.commands.generate_transcripts.VoxhelmTranscriptService",
        return_value=service,
    )
    output = StringIO()

    call_command("generate_transcripts", "--audio-id", str(audio.pk), "--force", stdout=output)

    assert "updated audio=" in output.getvalue()
    task_ref = service.generate_for_audio.call_args.kwargs["task_ref"]
    assert task_ref.startswith(f"cast-audio-{audio.pk}-")


@pytest.mark.django_db
def test_generate_transcripts_reports_errors_and_raises(mocker, audio):
    service = mocker.Mock()
    service.generate_for_audio.side_effect = VoxhelmError("backend exploded")
    mocker.patch(
        "cast.management.commands.generate_transcripts.VoxhelmTranscriptService",
        return_value=service,
    )
    output = StringIO()
    error_output = StringIO()

    with pytest.raises(CommandError, match="1 transcript generations failed"):
        call_command("generate_transcripts", "--audio-id", str(audio.pk), stdout=output, stderr=error_output)

    assert "error audio=" in error_output.getvalue()
    assert "processed=1 created=0 updated=0 skipped=0 errors=1" in output.getvalue()


def test_generate_transcripts_resolve_targets_skips_duplicates_and_unsaved(mocker):
    from cast.management.commands.generate_transcripts import Command

    shared_audio = SimpleNamespace(pk=5)
    episode_queryset = mocker.Mock()
    episode_queryset.select_related.return_value = episode_queryset
    episode_queryset.order_by.return_value = [SimpleNamespace(pk=1, podcast_audio_id=5, podcast_audio=shared_audio)]
    direct_queryset = mocker.Mock()
    direct_queryset.select_related.return_value = direct_queryset
    direct_queryset.order_by.return_value = [shared_audio, SimpleNamespace(pk=None)]
    mocker.patch("cast.management.commands.generate_transcripts.Episode.objects.filter", return_value=episode_queryset)
    mocker.patch("cast.management.commands.generate_transcripts.Audio.objects.filter", return_value=direct_queryset)

    targets = Command()._resolve_targets(episode_ids=[1], audio_ids=[5])

    assert [target.audio for target in targets] == [shared_audio]
    assert targets[0].episode.pk == 1


def test_generate_transcripts_resolve_targets_skips_unsaved_episode_audio(mocker):
    from cast.management.commands.generate_transcripts import Command

    episode_queryset = mocker.Mock()
    episode_queryset.select_related.return_value = episode_queryset
    episode_queryset.order_by.return_value = [
        SimpleNamespace(pk=1, podcast_audio_id=7, podcast_audio=SimpleNamespace(pk=None))
    ]
    direct_queryset = mocker.Mock()
    direct_queryset.select_related.return_value = direct_queryset
    direct_queryset.order_by.return_value = []
    mocker.patch("cast.management.commands.generate_transcripts.Episode.objects.filter", return_value=episode_queryset)
    mocker.patch("cast.management.commands.generate_transcripts.Audio.objects.filter", return_value=direct_queryset)

    assert Command()._resolve_targets(episode_ids=[1], audio_ids=[]) == []


@pytest.mark.django_db
@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("seconds", [-1, 0, 1])
def test_media_stale_age_boundary(mocker, settings, capsys, delete, seconds):
    settings.CAST_MEDIA_STALE_MIN_AGE_DAYS = 3
    now = timezone.now()
    production = StubWalkStorage({"cast_audio/stale.mp3": b"stale"})
    mocker.patch("cast.management.commands.media_stale.timezone.now", return_value=now)
    mocker.patch.object(production, "get_modified_time", return_value=now - timedelta(days=3, seconds=seconds))
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(production, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())

    call_command("media_stale", delete=delete)

    assert production.deleted == (["cast_audio/stale.mp3"] if delete and seconds >= 0 else [])
    assert f"skipped-too-young={int(seconds < 0)}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "kind", ["unsupported", "missing", "none", "naive", "created", "recent_creation", "no_creation"]
)
def test_media_stale_storage_timestamps(mocker, kind):
    storage = StubWalkStorage({})
    cutoff = timezone.now() - timedelta(days=7)
    old = cutoff - timedelta(days=1)
    if kind == "unsupported":
        mocker.patch.object(storage, "get_modified_time", side_effect=NotImplementedError)
    elif kind == "missing":
        mocker.patch.object(storage, "get_modified_time", side_effect=FileNotFoundError)
    elif kind == "none":
        mocker.patch.object(storage, "get_modified_time", return_value=None)
    elif kind == "naive":
        mocker.patch.object(storage, "get_modified_time", return_value=timezone.make_naive(old))
    elif kind == "created":
        mocker.patch.object(storage, "get_modified_time", side_effect=NotImplementedError)
        mocker.patch.object(storage, "get_created_time", return_value=old)
    elif kind == "no_creation":
        mocker.patch.object(storage, "get_created_time", return_value=None)
    else:
        mocker.patch.object(storage, "get_created_time", return_value=cutoff + timedelta(seconds=1))

    assert MediaStaleCommand.is_old_enough(storage, "cast_audio/file.mp3", cutoff) == (
        kind in {"naive", "created", "no_creation"}
    )


def test_media_stale_unknown_age_is_reported(mocker, capsys):
    storage = StubWalkStorage({"cast_audio/unknown.mp3": b"unknown"})
    mocker.patch.object(storage, "get_modified_time", side_effect=NotImplementedError)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    call_command("media_stale", delete=True)
    assert storage.deleted == []
    output = capsys.readouterr().out
    assert "Skipped too young or unknown age: cast_audio/unknown.mp3" in output
    assert "skipped-too-young=1" in output


@pytest.mark.django_db
@pytest.mark.parametrize("options", [{}, {"prefix": "cast_videos"}])
def test_media_stale_reference_created_after_selection(mocker, video, capsys, options):
    path = "cast_videos/in-flight.mp4"
    storage = StubWalkStorage({path: b"upload"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    original_get_paths = MediaStaleCommand.get_paths

    def select_and_reference(production, prefix):
        paths = original_get_paths(production, prefix)
        # Candidate snapshot has already been taken; the upload now saves its file name.
        Video.objects.filter(pk=video.pk).update(original=path)
        return paths

    mocker.patch.object(MediaStaleCommand, "get_paths", side_effect=select_and_reference)
    call_command("media_stale", delete=True, **options)
    assert storage.deleted == []
    assert "skipped-newly-referenced=1" in capsys.readouterr().out


@pytest.mark.django_db
@pytest.mark.parametrize("options", [{}, {"prefix": "cast_videos"}])
@pytest.mark.parametrize(
    "alias",
    [
        "Cast_Videos/movie.mp4",
        "caſt_videos/movie.mp4",
        "cast_videos/./movie.mp4",
        "./cast_videos/movie.mp4",
        "alias/movie.mp4",
    ],
)
def test_filesystem_cleanup_rechecks_local_alias(mocker, tmp_path, video, alias, options):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    directory = tmp_path / "cast_videos"
    directory.mkdir()
    movie = directory / "movie.mp4"
    movie.write_bytes(b"movie")
    (tmp_path / "alias").symlink_to(directory, target_is_directory=True)
    aliases_match = (tmp_path / alias).exists()
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)

    def save_reference_and_size(path):
        Video.objects.filter(pk=video.pk).update(original=alias)
        return len(b"movie")

    mocker.patch.object(storage, "size", side_effect=save_reference_and_size)
    call_command("media_stale", "--delete", **options)
    assert movie.exists() == aliases_match


@pytest.mark.django_db
def test_local_reference_recheck_ignores_rows_of_other_files(tmp_path, video):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    directory = tmp_path / "cast_videos"
    directory.mkdir()
    (directory / "movie.mp4").write_bytes(b"movie")
    (directory / "other.mp4").write_bytes(b"other")
    Video.objects.filter(pk=video.pk).update(original="cast_videos/other.mp4")
    assert not MediaStaleCommand.is_referenced("cast_videos/movie.mp4", storage)

    (directory / "hardlink.mp4").hardlink_to(directory / "movie.mp4")
    Video.objects.filter(pk=video.pk).update(original="cast_videos/hardlink.mp4")
    assert MediaStaleCommand.is_referenced("cast_videos/movie.mp4", storage)


@pytest.mark.django_db
@pytest.mark.parametrize("rendition", [False, True])
def test_media_stale_fresh_image_reference(image, rendition):
    referenced = image.get_rendition("fill-1x1") if rendition else image
    assert MediaStaleCommand.is_referenced(referenced.file.name)


class SplitImageRenditionRouter:
    def __init__(self, image_alias, rendition_alias):
        self.aliases = {Image: image_alias, Rendition: rendition_alias}

    def db_for_read(self, model, **hints):
        return self.aliases.get(model)


@pytest.mark.django_db(databases=["default", "migration_other"])
@pytest.mark.parametrize(
    "image_alias, rendition_alias", [("default", "migration_other"), ("migration_other", "default")]
)
def test_media_stale_finds_renditions_on_either_read_alias(image, settings, image_alias, rendition_alias):
    rendition = image.get_rendition("fill-1x1").file.name
    settings.DATABASE_ROUTERS = [SplitImageRenditionRouter(image_alias, rendition_alias)]

    assert rendition in MediaStaleCommand.get_image_paths()
    assert MediaStaleCommand.is_referenced(rendition)


class ReadWriteRouter:
    def __init__(self, read_alias, write_alias):
        self.read_alias, self.write_alias = read_alias, write_alias

    def db_for_read(self, model, **hints):
        return self.read_alias

    def db_for_write(self, model, **hints):
        return self.write_alias


@pytest.mark.django_db(databases=["default", "migration_other"])
@pytest.mark.parametrize("read_alias, write_alias", [("migration_other", "default"), ("default", "migration_other")])
@pytest.mark.parametrize("rendition", [False, True])
def test_media_stale_reads_references_on_read_and_write_alias(
    image, audio, settings, rendition, read_alias, write_alias
):
    paths = [image.get_rendition("fill-1x1").file.name if rendition else image.file.name, audio.m4a.name]
    settings.DATABASE_ROUTERS = [ReadWriteRouter(read_alias, write_alias)]

    assert all(MediaStaleCommand.is_referenced(path) for path in paths)
    assert not MediaStaleCommand.is_referenced("images/unreferenced.jpg")
    assert paths[0] in MediaStaleCommand.get_image_paths()


@pytest.mark.django_db(databases=["default", "migration_other"])
@pytest.mark.parametrize("late_reference", [False, True])
def test_media_stale_protects_configured_images_and_renditions(image, settings, mocker, capsys, late_reference):
    standard = image.renditions.create(filter_spec="original", file="images/standard.jpg", width=1, height=1)
    original, thumbnail, orphan = "original_images/custom.jpg", "images/custom.jpg", "images/orphan.jpg"
    poster = "original_images/poster.jpg"
    kept = {
        image.file.name: b"standard",
        standard.file.name: b"standard rendition",
        original: b"custom",
        poster: b"custom poster",
        thumbnail: b"custom rendition",
    }
    storage = StubOverwriteStorage({**kept, orphan: b"orphan"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    settings.WAGTAILIMAGES_IMAGE_MODEL = "preview_image_app.PreviewImage"
    settings.DATABASE_ROUTERS = [ReadWriteRouter("migration_other", "default")]

    def save_references():
        PreviewImage.objects.using("default").create(
            pk=image.pk,
            collection_id=image.collection_id,
            file=original,
            poster=poster,
            width=1,
            height=1,
            title="Custom",
        )
        PreviewRendition.objects.using("default").create(
            pk=standard.pk, image_id=image.pk, file=thumbnail, width=1, height=1, filter_spec="original"
        )

    if late_reference:
        inventory = MediaStaleCommand.get_models_paths

        def inventory_before_upload(command):
            paths = inventory(command)
            save_references()
            return paths

        mocker.patch.object(MediaStaleCommand, "get_models_paths", inventory_before_upload)
    else:
        save_references()
        call_command("media_stale")
        preview = capsys.readouterr().out
        assert orphan in preview
        assert "candidates=1 deleted=0" in preview
        assert storage.deleted == []

    call_command("media_stale", delete=True)
    output = capsys.readouterr().out
    assert f"skipped-newly-referenced={3 if late_reference else 0}" in output
    assert storage.deleted == [orphan]
    assert storage._files == kept


def test_media_stale_file_replaced_after_selection(mocker, capsys):
    now = timezone.now()
    storage = StubWalkStorage({"cast_audio/stale.mp3": b"stale"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(storage, "get_modified_time", side_effect=[now - timedelta(days=8), now])
    call_command("media_stale", delete=True)
    assert storage.deleted == []
    assert "skipped-too-young=1" in capsys.readouterr().out


@pytest.mark.django_db
@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("aware_storage_time", [False, True])
def test_media_stale_without_timezone_support(mocker, settings, delete, aware_storage_time):
    settings.USE_TZ = False
    storage = StubWalkStorage({"cast_audio/old.mp3": b"old"})
    old = timezone.now() - timedelta(days=8)
    if aware_storage_time:
        old = timezone.make_aware(old)
    mocker.patch.object(storage, "get_modified_time", return_value=old)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    call_command("media_stale", delete=delete)
    assert storage.deleted == (["cast_audio/old.mp3"] if delete else [])


@pytest.mark.parametrize("age", [-1, None, "7", True])
def test_media_stale_rejects_invalid_min_age(mocker, settings, age):
    settings.CAST_MEDIA_STALE_MIN_AGE_DAYS = age
    storage = StubWalkStorage({"cast_audio/new.mp3": b"new"})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    with pytest.raises(CommandError, match="must be a non-negative integer"):
        call_command("media_stale", delete=True)
    assert storage.deleted == []


def test_media_stale_naive_times_use_default_timezone(mocker, settings):
    settings.TIME_ZONE = "UTC"
    storage = StubWalkStorage({})
    cutoff = timezone.now() - timedelta(days=7)
    young = timezone.make_naive(cutoff + timedelta(minutes=30), timezone.get_default_timezone())
    mocker.patch.object(storage, "get_modified_time", return_value=young)
    with timezone.override("Europe/Berlin"):
        assert not MediaStaleCommand.is_old_enough(storage, "cast_audio/file.mp3", cutoff)


def test_media_stale_backend_metadata_error(mocker):
    storage = StubWalkStorage({})
    mocker.patch.object(storage, "get_modified_time", side_effect=RuntimeError("backend metadata unavailable"))
    assert not MediaStaleCommand.is_old_enough(storage, "cast_audio/file.mp3", timezone.now())


def test_media_replace_preserves_preexisting_staging_key(mocker):
    source = StubLocalStorage({"foo.jpg": b"replacement"})
    target = StubProductionStorage()
    target.add("occupied.tmp", b"unrelated")
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)
    mocker.patch("cast.management.commands.media_replace.temporary_refresh_path", return_value="occupied.tmp")
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(target, object())
    )
    errors = StringIO()
    with pytest.raises(CommandError):
        call_command("media_replace", "foo.jpg", yes=True, stdout=StringIO(), stderr=errors)
    assert "staging key already exists occupied.tmp" in errors.getvalue()
    assert target._files == {"occupied.tmp": b"unrelated"}
    assert target.saved == target.deleted == []


def test_media_replace_checks_the_normalized_staging_key(mocker):
    source = StubLocalStorage({"foo.jpg": b"replacement"})
    target = StubProductionStorage()
    target.add("dir/occupied.tmp", b"recovery copy")
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)
    mocker.patch("cast.management.commands.media_replace.temporary_refresh_path", return_value="dir\\./occupied.tmp")
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(target, object())
    )
    errors = StringIO()
    with pytest.raises(CommandError):
        call_command("media_replace", "foo.jpg", yes=True, stdout=StringIO(), stderr=errors)
    assert "staging key already exists dir/occupied.tmp" in errors.getvalue()
    assert target._files == {"dir/occupied.tmp": b"recovery copy"}
    assert target.saved == target.deleted == []


def test_media_replace_retains_unconfirmed_requested_stage(mocker):
    production = StubProductionStorage()
    production.add("foo.jpg", b"original")
    local = StubLocalStorage({"foo.jpg": b"replacement"})
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(production, object())
    )
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=local)
    stage = "foo.jpg.django-cast-refresh-" + "a" * 32 + ".tmp"
    mocker.patch("cast.management.commands.media_replace.temporary_refresh_path", return_value=stage)

    def fail_save(name, content):
        production.add(name, content.read(3))
        raise OSError("partial staging failure")

    mocker.patch.object(production, "save", side_effect=fail_save)
    errors = StringIO()
    with pytest.raises(CommandError):
        call_command("media_replace", "foo.jpg", yes=True, stderr=errors, stdout=StringIO())
    assert "partial staging failure" in errors.getvalue()
    assert f"staging write to {stage} was not confirmed" in errors.getvalue()
    # Without a returned name the key may belong to a concurrent writer, so it is not deleted.
    assert production._files == {"foo.jpg": b"original", stage: b"rep"}
    assert production.deleted == []


@pytest.mark.parametrize(
    "command,refresh", [("media_backup", False), ("media_backup", True), ("media_restore", False)]
)
def test_media_sync_partial_failure_reports_and_continues(mocker, command, refresh):
    source = StubOverwriteStorage({"bad.mp4": b"bad", "good.mp4": b"good"})
    target = StubOverwriteStorage()
    storages_pair = (target, source) if command == "media_restore" else (source, target)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=storages_pair)
    original_open = source.open

    def open_file(path, mode):
        if path == "bad.mp4":
            raise OSError("synthetic copy failure")
        return original_open(path, mode)

    mocker.patch.object(source, "open", side_effect=open_file)
    output, errors = StringIO(), StringIO()
    options = {"refresh_changed": refresh} if command == "media_backup" else {}
    with pytest.raises(CommandError, match="1 path"):
        call_command(command, stdout=output, stderr=errors, **options)
    assert target._files == {"good.mp4": b"good"}
    assert "copied=1 refreshed=0 unchanged=0 errors=1" in output.getvalue()
    assert "bad.mp4" in errors.getvalue()


def test_refresh_retains_verified_recovery_after_partial_final_write(mocker):
    from cast.management.commands.storage_backend import refresh_existing_file, sync_media_files

    source = StubOverwriteStorage({"video.mp4": b"complete synthetic new bytes"})
    target = StubOverwriteStorage({"video.mp4": b"old bytes"})
    original_save = target.save

    def fail_final(name, content):
        if name == "video.mp4":
            target._files[name] = content.read(3)
            source._files.clear()  # the source is gone when recovery is needed
            raise OSError("partial final write")
        return original_save(name, content)

    mocker.patch.object(target, "save", side_effect=fail_final)
    errors = []
    with pytest.raises(OSError, match="partial final write"):
        refresh_existing_file(source, target, "video.mp4", report_error=errors.append)
    assert len(target.staged()) == 1
    key = target.staged()[0]
    assert target._files[key] == b"complete synthetic new bytes"
    assert any(key in message for message in errors)
    restored = StubOverwriteStorage({})
    result = sync_media_files(target, restored)
    assert key not in restored._files  # quarantined, never auto-promoted by restore
    assert result.copied == 1


@pytest.mark.django_db
@pytest.mark.parametrize("unknown", [False, True])
def test_recalc_video_posters_validates_all_selected_ids_before_publication(video, mocker, unknown):
    from cast.management.commands import recalc_video_posters

    _, other = Video.objects.bulk_create(
        [Video(user=video.user, collection=video.collection, original=f"{i}.mp4") for i in range(2)]
    )
    mocker.patch.object(recalc_video_posters, "VIDEO_BATCH_SIZE", 1)
    publish = mocker.patch.object(Video, "publish_missing_poster", autospec=True)
    args = ["--video", str(other.pk), "--video", str(video.pk), "--video", str(other.pk)]
    output = StringIO()
    if unknown:
        missing = other.pk + 1
        with pytest.raises(CommandError, match=f"Unknown video IDs: {missing}"):
            call_command("recalc_video_posters", *args, "--video", str(missing), stdout=output)
        publish.assert_not_called()
    else:
        call_command("recalc_video_posters", *args, stdout=output)
        assert [call.args[0].pk for call in publish.call_args_list] == [video.pk, other.pk]
        assert "processed=2 errors=0" in output.getvalue()


@pytest.mark.django_db
def test_recalc_video_posters_reports_selected_video_deleted_after_preflight(video, mocker):
    from cast.management.commands import recalc_video_posters

    (other,) = Video.objects.bulk_create([Video(user=video.user, collection=video.collection, original="other.mp4")])
    mocker.patch.object(recalc_video_posters, "VIDEO_BATCH_SIZE", 1)
    mocker.patch.object(Video, "publish_missing_poster", autospec=True, side_effect=lambda _: other.delete())
    with pytest.raises(CommandError, match=f"Selected videos disappeared: {other.pk}"):
        call_command("recalc_video_posters", "--video", str(video.pk), "--video", str(other.pk))


@pytest.mark.django_db
def test_recalc_video_posters_closes_bounded_pages_before_publication(video, mocker, tmp_path):
    from cast.management.commands import recalc_video_posters

    extra_videos = Video.objects.bulk_create(
        [Video(user=video.user, collection=video.collection, original=f"synthetic-{i}.mp4") for i in range(4)]
    )
    initial_ids = [video.pk, *(item.pk for item in extra_videos)]
    late_pk = initial_ids[-1] + 1
    mocker.patch.object(recalc_video_posters, "VIDEO_BATCH_SIZE", 2)
    progress = mocker.spy(recalc_video_posters, "track")
    storage = FileSystemStorage(location=tmp_path)
    mocker.patch.object(Video._meta.get_field("poster"), "storage", storage)
    loaded = []
    seen = []
    cursor_states = []
    cursors = []
    original_cursor = connection.cursor
    original_from_db = Video.from_db

    def cursor():
        result = original_cursor()
        cursors.append(mocker.spy(result, "close"))
        return result

    def from_db(cls, db, field_names, values):
        item = original_from_db(db, field_names, values)
        if item.pk != initial_ids[-1]:  # The deletion also loads its target.
            loaded.append(item.pk)
        return item

    def generate(item):
        cursor_states.append(all(close.called for close in cursors))
        seen.append((item.pk, list(loaded)))
        if item.pk == video.pk:
            Video.objects.bulk_create(
                [Video(pk=late_pk, user=video.user, collection=video.collection, original="late.mp4")]
            )
            Video.objects.filter(pk=initial_ids[-1]).delete()
        item.poster.save(f"{item.pk}.jpg", ContentFile(b"synthetic poster"), save=False)

    mocker.patch.object(connection, "cursor", side_effect=cursor)
    mocker.patch.object(Video, "from_db", classmethod(from_db))
    mocker.patch.object(Video, "_create_poster", generate)
    output = StringIO()
    call_command("recalc_video_posters", stdout=output, stderr=StringIO())

    assert cursor_states and all(cursor_states)
    assert seen == [
        (pk, initial_ids[:2] if index < 2 else initial_ids[:4]) for index, pk in enumerate(initial_ids[:4])
    ]
    assert progress.call_args.kwargs["total"] == len(initial_ids)
    assert "processed=4 errors=0" in output.getvalue()
    posters = dict(Video.objects.values_list("pk", "poster"))
    assert not posters[late_pk]
    assert all(storage.exists(posters[pk]) for pk in initial_ids[:4])


@pytest.mark.parametrize("sink", ["callback", "logger"])
def test_refresh_cleans_owned_stages_when_recovery_reporting_fails(mocker, sink):
    from cast.management.commands import storage_backend as media

    path = "video.mp4"
    source = StubOverwriteStorage({path: b"new"})
    target = StubOverwriteStorage({path: b"old"})
    original_save = target.save
    overwrite_error = OSError("partial overwrite")
    report = mocker.Mock(side_effect=RuntimeError("diagnostics unavailable"))
    if sink == "logger":
        mocker.patch.object(media.logger, "warning", report)

    def save(name, content):
        if name == path:
            raise overwrite_error
        original_save(name, content)
        renamed = name.removesuffix(".tmp") + "_renamed.tmp"
        target._files[renamed] = target._files[name]
        return renamed

    mocker.patch.object(target, "save", side_effect=save)
    with pytest.raises(OSError, match="partial overwrite") as exc:
        media.refresh_existing_file(source, target, path, report_error=report if sink == "callback" else None)

    (key,) = target.staged()
    assert target._files[key] == b"new"
    assert target.deleted == target.saved
    assert exc.value is overwrite_error
    assert any(key in note for note in exc.value.__notes__)
    report.assert_called_once()


def test_sync_continues_when_error_reporting_fails(mocker):
    from cast.management.commands.storage_backend import sync_media_files

    source = StubOverwriteStorage({"bad.mp4": b"bad", "good.mp4": b"good"})
    target = StubOverwriteStorage()
    original_open = source.open
    report = mocker.Mock(side_effect=OSError("diagnostics unavailable"))

    def open_file(name, mode):
        if name == "bad.mp4":
            raise OSError("unreadable source")
        return original_open(name, mode)

    mocker.patch.object(source, "open", side_effect=open_file)
    result = sync_media_files(source, target, report_error=report)

    assert (result.copied, result.errors) == (1, 1)
    assert target._files == {"good.mp4": b"good"}
    report.assert_called_once_with("error syncing bad.mp4: unreadable source")


@pytest.mark.parametrize("delete", [False, True])
def test_media_stale_preserves_reserved_recovery_keys(mocker, capsys, delete):
    orphan = "cast_audio/old.django-cast-refresh-example.tmp"
    stages = {
        f"cast_audio/active.mp3.django-cast-refresh-{'a' * 32}.tmp",
        f"cast_audio/active.mp3.django-cast-replace-{'b' * 32}_generated.tmp",
    }
    storage = StubOverwriteStorage({key: b"synthetic bytes" for key in (orphan, *stages)})
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)
    size = mocker.spy(storage, "size")

    call_command("media_stale", delete=delete)

    assert storage.deleted == ([orphan] if delete else [])
    assert stages <= storage._files.keys()
    size.assert_called_once_with(orphan)
    output = capsys.readouterr().out
    assert "candidates=1" in output
    assert "skipped-reserved=2" in output
    for stage in stages:
        assert f"Kept reserved media staging key: {stage}" in output


@pytest.mark.parametrize("modified", ["failed", "failed-on-recheck", "missing-value", "unsupported"])
def test_media_stale_uses_creation_only_when_modification_is_unsupported(mocker, capsys, modified):
    path = "cast_audio/old.mp3"
    now = timezone.now()
    old = now - timedelta(days=8)
    storage = StubOverwriteStorage({path: b"synthetic bytes"})
    mocker.patch.object(storage, "get_created_time", return_value=old)
    if modified == "failed":
        mocker.patch.object(storage, "get_modified_time", side_effect=OSError("metadata request failed"))
    elif modified == "failed-on-recheck":
        mocker.patch.object(storage, "get_modified_time", side_effect=[old, OSError("metadata request failed")])
    elif modified == "missing-value":
        mocker.patch.object(storage, "get_modified_time", return_value=None)
    else:
        mocker.patch.object(storage, "get_modified_time", side_effect=NotImplementedError)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)

    call_command("media_stale", delete=True)

    assert storage.deleted == ([path] if modified == "unsupported" else [])
    assert f"skipped-too-young={int(modified != 'unsupported')}" in capsys.readouterr().out
