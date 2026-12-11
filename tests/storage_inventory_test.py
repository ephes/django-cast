"""Untrusted storage listings stay inside a finite portable inventory."""

from contextlib import nullcontext
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from cast.management.commands.media_stale import Command as MediaStaleCommand
from cast.management.commands.storage_backend import media_publication_lock
from cast.utils import storage_walk_paths
from tests.management_command_helpers import StubOverwriteStorage


@pytest.mark.parametrize("name", ["..", ".", "", "../escape", "/absolute", "a/b", r"a\b", r"C:\escape", "a\x00b"])
@pytest.mark.parametrize("kind", ["directory", "file"])
def test_listing_refuses_unsafe_components_before_copy(mocker, name, kind):
    source, target = StubOverwriteStorage(), StubOverwriteStorage()
    listing = ([name], ["healthy"]) if kind == "directory" else ([], ["healthy", name])
    listing_mock = mocker.patch.object(source, "listdir", return_value=listing)
    open_mock = mocker.patch.object(source, "open")
    save_mock = mocker.patch.object(target, "save")
    mocker.patch(
        "cast.management.commands.media_backup.get_production_and_backup_storage", return_value=(source, target)
    )
    errors = StringIO()
    with pytest.raises(CommandError, match="could not be backed up"):
        call_command("media_backup", stdout=StringIO(), stderr=errors)
    assert "inventory" in errors.getvalue()
    listing_mock.assert_called_once_with("")
    open_mock.assert_not_called()
    save_mock.assert_not_called()


def test_colon_names_are_ordinary_posix_and_s3_keys(mocker):
    source = StubOverwriteStorage()
    mocker.patch.object(
        source, "listdir", side_effect=[(["2026-11-14T10:00"], ["Episode 1: Intro.mp3"]), ([], ["a:b"])]
    )
    mocker.patch("cast.utils.UNSAFE_COMPONENT_CHARACTERS", ("/", "\\", "\x00"))
    assert set(storage_walk_paths(source)) == {"Episode 1: Intro.mp3", "2026-11-14T10:00/a:b"}


def test_colon_names_are_refused_with_windows_semantics(mocker):
    from cast.utils import StorageInventoryError

    source = StubOverwriteStorage()
    mocker.patch.object(source, "listdir", return_value=([], ["C:escape"]))
    mocker.patch("cast.utils.UNSAFE_COMPONENT_CHARACTERS", ("/", "\\", "\x00", ":"))
    with pytest.raises(StorageInventoryError):
        list(storage_walk_paths(source))


@pytest.mark.parametrize("command", ["media_stale", "media_sizes"])
def test_inventory_refusal_is_a_command_error(mocker, command):
    source = StubOverwriteStorage()
    mocker.patch.object(source, "listdir", return_value=([], ["a\x00b"]))
    module = f"cast.management.commands.{command}"
    if command == "media_stale":
        from cast.management.commands.media_stale import Command

        mocker.patch(f"{module}.get_production_and_backup_storage", return_value=(source, None))
        mocker.patch.object(Command, "get_models_paths", return_value=set())
        source.listdir.side_effect = [(["cast_audio", "broken"], []), ([], ["stale.mp3"]), ([], ["a\x00b"])]
        size = mocker.spy(source, "size")
        delete = mocker.spy(source, "delete")

        with pytest.raises(CommandError, match="media inventory incomplete"):
            call_command("media_stale", delete=True)

        size.assert_not_called()
        delete.assert_not_called()
    else:
        source._files["healthy"] = b"abc"
        source.listdir.side_effect = [(["bad"], ["healthy"]), ([], ["a\x00b"])]
        mocker.patch(f"{module}.storages", {"production": source})
        output = StringIO()

        with pytest.raises(CommandError, match="media inventory incomplete"):
            call_command(command, "--top", "1", stdout=output)
        assert output.getvalue() == ""


@pytest.mark.parametrize("delete", [False, True])
def test_media_stale_lists_and_sizes_only_selected_tree(mocker, capsys, delete):
    orphan = "cast_videos/nested/orphan.mp4"
    young = "cast_videos/new.mp4"
    reserved = "cast_videos/active.django-cast-refresh-" + "0" * 32 + ".tmp"
    files = dict.fromkeys([orphan, young, reserved, "cast_audio/orphan.mp3", "cast_videos_old/old.mp4"], b"media")
    storage = StubOverwriteStorage(files)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)
    now = timezone.now()
    mocker.patch.object(
        storage, "get_modified_time", side_effect=lambda path: now if path == young else now - timedelta(days=8)
    )
    listing = mocker.spy(storage, "listdir")
    size = mocker.spy(storage, "size")

    call_command("media_stale", "--prefix", "cast_videos", delete=delete)

    # The first listing only checks that the selected directory exists.
    assert [args[0] for args, _ in listing.call_args_list] == ["cast_videos", "cast_videos", "cast_videos/nested"]
    size.assert_called_once_with(orphan)
    assert storage.saved == []
    assert storage.deleted == ([orphan] if delete else [])
    assert f"candidates=1 deleted={int(delete)} skipped-reserved=1 skipped-too-young=1" in capsys.readouterr().out


def test_unreadable_filesystem_root_refuses_a_scoped_run(tmp_path, mocker):
    import errno

    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch("os.scandir", side_effect=PermissionError(errno.EACCES, "denied"))

    with pytest.raises(CommandError, match="needs to list the media storage root"):
        call_command("media_stale", "--prefix", "cast_videos")


def test_linked_selected_directory_is_never_listed_on_a_storage_subclass(tmp_path, mocker, capsys):
    from django.core.files.storage import FileSystemStorage

    class MediaStorage(FileSystemStorage):
        pass

    (tmp_path / "cast_audio").mkdir()
    (tmp_path / "cast_audio/track.mp3").write_bytes(b"track")
    (tmp_path / "cast_videos").symlink_to(tmp_path / "cast_audio", target_is_directory=True)
    storage = MediaStorage(location=tmp_path)
    listing = mocker.spy(storage, "listdir")
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)

    call_command("media_stale", "--prefix", "cast_videos", "--delete")

    listing.assert_not_called()
    assert "candidates=0 deleted=0" in capsys.readouterr().out
    assert (tmp_path / "cast_audio/track.mp3").exists()


def test_uncreated_filesystem_root_is_an_empty_selection(tmp_path, mocker, capsys):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path / "never-created")
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())

    call_command("media_stale", "--prefix", "cast_videos")
    assert "candidates=0 deleted=0" in capsys.readouterr().out


@pytest.mark.parametrize("backend", ["memory", "filesystem-subclass"])
def test_missing_selected_directory_is_an_empty_selection(tmp_path, mocker, capsys, backend):
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage, InMemoryStorage

    class MediaStorage(FileSystemStorage):
        pass

    storage = InMemoryStorage() if backend == "memory" else MediaStorage(location=tmp_path)
    storage.save("cast_audio/track.mp3", ContentFile(b"track"))
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)

    call_command("media_stale", "--prefix", "cast_videos", "--delete")
    assert "candidates=0 deleted=0" in capsys.readouterr().out
    assert storage.exists("cast_audio/track.mp3")

    storage.save("cast_videos/movie.mp4", ContentFile(b"movie"))
    call_command("media_stale", "--prefix", "cast_videos", "--delete")
    assert "candidates=1 deleted=1" in capsys.readouterr().out
    assert not storage.exists("cast_videos/movie.mp4")
    assert storage.exists("cast_audio/track.mp3")


def test_unicode_hierarchy_and_requested_prefix(mocker):
    source = StubOverwriteStorage()
    mocker.patch.object(source, "listdir", side_effect=[(["日本語"], ["é.jpg"]), ([], ["音声.mp3"])])
    assert set(storage_walk_paths(source, "album")) == {"album/é.jpg", "album/日本語/音声.mp3"}


@pytest.mark.parametrize("prefix", ["../outside", "/absolute", r"a\b", "a//b"])
def test_invalid_start_prefix_does_not_list(mocker, prefix):
    storage = StubOverwriteStorage()
    listing = mocker.patch.object(storage, "listdir")
    with pytest.raises(ValueError):
        list(storage_walk_paths(storage, prefix))
    listing.assert_not_called()


@pytest.mark.parametrize("mode", ["depth", "directories", "files", "repeat"])
def test_inventory_work_has_finite_limits(mocker, mode):
    from cast import utils

    storage = StubOverwriteStorage()
    mocker.patch.object(utils, "MAX_STORAGE_DEPTH", 3, create=True)
    mocker.patch.object(utils, "MAX_STORAGE_DIRECTORIES", 4, create=True)
    mocker.patch.object(utils, "MAX_STORAGE_FILES", 3, create=True)
    listings = {
        "depth": lambda path: (["next"], []),
        "directories": lambda path: (["a", "b", "c", "d"], []),
        "files": lambda path: ([], ["a", "b", "c", "d"]),
        "repeat": lambda path: (["same", "same"], []),
    }
    listing = mocker.patch.object(storage, "listdir", side_effect=listings[mode])
    with pytest.raises(ValueError, match="inventory"):
        list(storage_walk_paths(storage))
    assert listing.call_count <= 4


def test_inventory_failure_retains_completed_paths_and_reports_incomplete(mocker):
    source = StubOverwriteStorage({"healthy": b"ok"})
    target = StubOverwriteStorage()
    mocker.patch.object(source, "listdir", side_effect=[(["bad"], ["healthy"]), ([".."], [])])
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage", return_value=(target, source)
    )
    output = StringIO()
    with pytest.raises(CommandError):
        call_command("media_restore", stdout=output, stderr=StringIO())
    assert target._files == {"healthy": b"ok"}
    assert "copied=1 refreshed=0 unchanged=0 errors=1" in output.getvalue()


def test_restore_preview_counts_only_readable_missing_files(mocker):
    reserved = "media.django-cast-refresh-" + "0" * 32 + ".tmp"
    backup = StubOverwriteStorage({"missing": b"data", "existing": b"old", reserved: b"stage"})
    production = StubOverwriteStorage({"existing": b"new"})
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage", return_value=(production, backup)
    )
    output, errors = StringIO(), StringIO()
    call_command("media_restore", "--dry-run", stdout=output, stderr=errors)
    assert "planned=1 unchanged=1 errors=0" in output.getvalue()
    assert reserved in errors.getvalue()
    assert backup.opened == ["missing"]
    assert production.saved == production.deleted == backup.saved == backup.deleted == []


@pytest.mark.parametrize("failure", ["inventory", "exists", "read"])
def test_restore_preview_reports_partial_counts_on_read_error(mocker, failure):
    backup = StubOverwriteStorage({"healthy": b"data", "broken": b"unreadable"})
    production = StubOverwriteStorage()
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage", return_value=(production, backup)
    )
    mocker.patch.object(backup, "listdir", return_value=([], ["broken", "healthy"]))
    if failure == "inventory":
        mocker.patch.object(backup, "listdir", side_effect=[(["bad"], ["healthy"]), OSError("listing failed")])
    elif failure == "exists":
        mocker.patch.object(production, "exists", side_effect=[OSError("existence check failed"), False])
    else:
        mocker.patch.object(backup, "open", side_effect=[OSError("read failed"), backup.open("healthy", "rb")])
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match="Restore preview incomplete"):
        call_command("media_restore", "--dry-run", stdout=output, stderr=errors)
    assert "planned=1 unchanged=0 errors=1" in output.getvalue()
    assert ("incomplete storage inventory" if failure == "inventory" else "error syncing") in errors.getvalue()
    assert production.saved == production.deleted == backup.saved == backup.deleted == []


@pytest.mark.parametrize("command", ["media_restore", "media_backup"])
def test_writing_sync_propagates_backend_listing_failure(mocker, command):
    source, target = StubOverwriteStorage(), StubOverwriteStorage()
    mocker.patch.object(source, "listdir", side_effect=OSError("listing failed"))
    pair = (target, source) if command == "media_restore" else (source, target)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=pair)
    with pytest.raises(OSError, match="listing failed"):
        call_command(command)


def test_restore_preview_plans_a_repeated_listing_entry_once_without_holding_the_lock(mocker):
    backup = StubOverwriteStorage({"missing": b"data"})
    production = StubOverwriteStorage()
    mocker.patch.object(backup, "listdir", return_value=([], ["missing", "missing"]))
    original_open = backup.open

    def open_while_publisher_can_lock(name, mode):
        with media_publication_lock():
            pass
        return original_open(name, mode)

    mocker.patch.object(backup, "open", side_effect=open_while_publisher_can_lock)
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage", return_value=(production, backup)
    )
    output = StringIO()
    call_command("media_restore", "--dry-run", stdout=output, stderr=StringIO())
    assert "planned=1 unchanged=1 errors=0" in output.getvalue()
    assert backup.opened == ["missing"]


def test_restore_preview_does_not_fence_a_repeated_planned_entry(mocker):
    backup = StubOverwriteStorage({"missing": b"data"})
    production = StubOverwriteStorage()
    mocker.patch.object(backup, "listdir", return_value=([], ["missing", "missing"]))
    lock = mocker.patch(
        "cast.management.commands.storage_backend.media_publication_lock",
        side_effect=[nullcontext(), RuntimeError("media publication conflict")],
    )
    mocker.patch(
        "cast.management.commands.media_restore.get_production_and_backup_storage", return_value=(production, backup)
    )
    output = StringIO()
    call_command("media_restore", "--dry-run", stdout=output, stderr=StringIO())
    assert "planned=1 unchanged=1 errors=0" in output.getvalue()
    assert lock.call_count == 1


@pytest.mark.parametrize("subclass", [False, True])
@pytest.mark.parametrize("existing", [None, "Cast_Videos", "cast_videos"])
def test_scoped_filesystem_inventory_uses_stored_directory_spelling(tmp_path, mocker, capsys, existing, subclass):
    from django.core.files.storage import FileSystemStorage

    class MediaStorage(FileSystemStorage):
        pass

    storage = (MediaStorage if subclass else FileSystemStorage)(location=tmp_path)
    if existing:
        directory = tmp_path / existing
        directory.mkdir()
        (directory / "movie.mp4").write_bytes(b"movie")
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value={"Cast_Videos/movie.mp4"})
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)

    alias_exists = (tmp_path / "Cast_Videos/movie.mp4").exists()
    call_command("media_stale", "--prefix", "cast_videos", "--delete")

    deleted = int(existing == "cast_videos" and not alias_exists)
    assert f"candidates={deleted} deleted={deleted}" in capsys.readouterr().out
    if existing:
        assert (directory / "movie.mp4").exists() == (not deleted)


def test_scoped_cleanup_stays_out_of_symlinked_directories(tmp_path, mocker):
    from django.core.files.storage import FileSystemStorage

    videos = tmp_path / "cast_videos"
    videos.mkdir()
    audio = tmp_path / "cast_audio"
    audio.mkdir()
    track = audio / "track.mp3"
    track.write_bytes(b"track")
    (videos / "neighbor").symlink_to(audio, target_is_directory=True)
    (videos / "regular").write_bytes(b"video")
    storage = FileSystemStorage(location=tmp_path)
    listing = mocker.spy(storage, "listdir")
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value={"cast_videos/regular/missing"})
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
    mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)

    call_command("media_stale", "--prefix", "cast_videos", "--delete")

    listing.assert_called_once_with("cast_videos")
    assert track.read_bytes() == b"track"
    assert not (videos / "regular").exists()


@pytest.mark.parametrize("use_link", [True, False])
def test_directory_replaced_after_reference_check_cannot_redirect_cleanup(tmp_path, mocker, use_link):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    for name in ("cast_videos", "cast_audio"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "media").write_bytes(b"media")

    def replace_parent(*args):
        (tmp_path / "cast_videos").rename(tmp_path / "moved")
        if use_link:
            (tmp_path / "cast_videos").symlink_to(tmp_path / "cast_audio", target_is_directory=True)
        else:
            (tmp_path / "cast_audio").rename(tmp_path / "cast_videos")
        return False

    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
    mocker.patch.object(MediaStaleCommand, "is_referenced", side_effect=replace_parent)

    with pytest.raises((OSError, CommandError)):
        call_command("media_stale", "--prefix", "cast_videos", "--delete")

    assert (tmp_path / "cast_videos/media").read_bytes() == b"media"


def test_custom_filesystem_deletion_keeps_backend_semantics(tmp_path):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands.media_stale import LocalEntry, delete_candidate

    class RecordingStorage(FileSystemStorage):
        names = []

        def delete(self, name):
            self.names.append(name)

    storage = RecordingStorage(location=tmp_path)
    (tmp_path / "cast_videos").mkdir()
    (tmp_path / "cast_videos/movie").touch()
    delete_candidate(storage, "cast_videos/movie", LocalEntry.read(storage.path("cast_videos/movie")))
    assert storage.names == ["cast_videos/movie"]
    (tmp_path / "alias").symlink_to(tmp_path / "cast_videos", target_is_directory=True)
    with pytest.raises(CommandError, match="directory changed"):
        delete_candidate(storage, "alias/movie", None)
    (tmp_path / "cast_videos/other").touch()
    with pytest.raises(CommandError, match="file changed"):
        delete_candidate(storage, "cast_videos/other", None)
    assert storage.names == ["cast_videos/movie"]


def test_local_reference_lookup_distinguishes_unresolvable_and_unreadable(tmp_path, mocker):
    import errno

    from django.core.files.storage import FileSystemStorage

    from cast.management.commands.media_stale import local_file_id

    storage = FileSystemStorage(location=tmp_path)
    (tmp_path / "loop").symlink_to("loop")
    assert local_file_id(storage, "loop") is None
    mocker.patch("os.stat", side_effect=PermissionError(errno.EACCES, "denied"))
    with pytest.raises(PermissionError):
        local_file_id(storage, "unreadable")


def test_reparse_directory_is_a_link(mocker):
    import stat
    from types import SimpleNamespace

    from cast.utils import is_directory_link

    info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    mocker.patch("os.lstat", return_value=info)
    assert is_directory_link("junction")


def test_queued_directory_link_is_skipped_before_listing(tmp_path, mocker):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    (tmp_path / "cast_videos/sub").mkdir(parents=True)
    (tmp_path / "cast_videos/first").touch()
    (tmp_path / "cast_audio").mkdir()
    listing = mocker.spy(storage, "listdir")
    paths = iter(storage_walk_paths(storage, "cast_videos", skip_directory_symlinks=True))
    assert next(paths) == "cast_videos/first"
    (tmp_path / "cast_videos/sub").rmdir()
    (tmp_path / "cast_videos/sub").symlink_to(tmp_path / "cast_audio", target_is_directory=True)
    assert list(paths) == []
    listing.assert_called_once_with("cast_videos")


@pytest.mark.parametrize("change", ["entry", "target", "missing-target", "during-age-check"])
def test_cleanup_preserves_replaced_symlink_or_target(tmp_path, mocker, change):
    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    (tmp_path / "cast_videos").mkdir()
    target = tmp_path / "target"
    target.write_bytes(b"movie")
    entry = tmp_path / "cast_videos/movie"
    entry.symlink_to(target)

    def replace_link(*args):
        if change == "missing-target":
            target.unlink()
        elif change == "target":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"movie")
            replacement.replace(target)
        else:
            target.replace(entry)
        return False

    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    if change == "during-age-check":

        def check_age(*args):
            if entry.is_symlink():
                replace_link()
            return True

        mocker.patch.object(MediaStaleCommand, "is_old_enough", side_effect=check_age)
        mocker.patch.object(MediaStaleCommand, "is_referenced", return_value=False)
    else:
        mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)
        mocker.patch.object(MediaStaleCommand, "is_referenced", side_effect=replace_link)

    with pytest.raises(CommandError, match="file changed"):
        call_command("media_stale", "--prefix", "cast_videos", "--delete")

    if change == "missing-target":
        assert entry.is_symlink()
    else:
        assert entry.read_bytes() == b"movie"


def test_unreadable_candidate_identity_does_not_stop_preview(tmp_path, mocker, capsys):
    import errno
    import os

    from django.core.files.storage import FileSystemStorage

    storage = FileSystemStorage(location=tmp_path)
    directory = tmp_path / "cast_videos"
    directory.mkdir()
    unreadable = directory / "unreadable"
    unreadable.touch()
    (directory / "healthy").touch()
    stat_path = os.stat

    def read_stat(path, *args, **kwargs):
        if path == str(unreadable) and kwargs.get("follow_symlinks") is False:
            raise OSError(errno.EIO, "metadata unavailable")
        return stat_path(path, *args, **kwargs)

    mocker.patch("os.stat", side_effect=read_stat)
    mocker.patch(
        "cast.management.commands.media_stale.get_production_and_backup_storage", return_value=(storage, None)
    )
    mocker.patch.object(MediaStaleCommand, "get_models_paths", return_value=set())
    mocker.patch.object(MediaStaleCommand, "is_old_enough", return_value=True)

    call_command("media_stale", "--prefix", "cast_videos")

    output = capsys.readouterr().out
    assert "Skipped too young or unknown age: cast_videos/unreadable" in output
    assert "cast_videos/healthy" in output
    assert "candidates=1 deleted=0" in output


@pytest.mark.parametrize("command", ["media_backup", "media_restore"])
@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("custom", [False, True])
def test_local_sync_reports_links_below_configured_root(tmp_path, mocker, command, preview, custom):
    from django.core.files.storage import FileSystemStorage

    class SiteStorage(FileSystemStorage):
        def listdir(self, path):
            return super().listdir(path)

        def _open(self, name, mode="rb"):
            assert name == "nested/episode"
            return super()._open(name, mode)

        def size(self, name):
            assert name == "nested/episode"
            return super().size(name)

    media = tmp_path / "media"
    (media / "nested").mkdir(parents=True)
    (media / "nested/episode").write_bytes(b"episode")
    outside = tmp_path / "sibling"
    outside.mkdir()
    (outside / "fixture").write_bytes(b"fixture")
    (media / "linked-dir").symlink_to(outside, target_is_directory=True)
    (media / "nested/linked-file").symlink_to(outside / "fixture")
    (media / "dangling").symlink_to(outside / "missing")
    root = tmp_path / "configured"
    root.symlink_to(media, target_is_directory=True)
    source = (SiteStorage if custom else FileSystemStorage)(location=root)
    target = StubOverwriteStorage()
    pair = (source, target) if command == "media_backup" else (target, source)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=pair)
    output, errors = StringIO(), StringIO()
    call_command(command, dry_run=preview, stdout=output, stderr=errors)

    assert "skipped_links=3" in output.getvalue()
    assert "errors=0" in output.getvalue()
    for path in ["linked-dir", "nested/linked-file", "dangling"]:
        assert f"skipped linked media source {path}\n" in errors.getvalue()
    if preview:
        assert ("planned_copy=1" if command == "media_backup" else "planned=1") in output.getvalue()
        assert target._files == {}
    else:
        assert target._files == {"nested/episode": b"episode"}


@pytest.mark.parametrize("preview", [False, True])
def test_local_refresh_ignores_linked_source(tmp_path, mocker, preview):
    from django.core.files.storage import FileSystemStorage

    media = tmp_path / "media"
    media.mkdir()
    (media / "episode").write_bytes(b"new")
    (tmp_path / "fixture").write_bytes(b"fixture")
    (media / "linked").symlink_to(tmp_path / "fixture")
    target = StubOverwriteStorage({"episode": b"old", "linked": b"keep"})
    mocker.patch(
        "cast.management.commands.media_backup.get_production_and_backup_storage",
        return_value=(FileSystemStorage(location=media), target),
    )
    output = StringIO()
    call_command("media_backup", dry_run=preview, refresh_changed=True, stdout=output, stderr=StringIO())
    assert ("planned_refresh=1" if preview else "refreshed=1") in output.getvalue()
    assert "errors=0 skipped_links=1" in output.getvalue()
    assert target._files == {"episode": b"old" if preview else b"new", "linked": b"keep"}


@pytest.mark.parametrize("component", ["file", "directory"])
@pytest.mark.parametrize("custom", [False, True])
def test_local_source_checks_each_open_and_size(tmp_path, component, custom):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource

    class SiteStorage(FileSystemStorage):
        def path(self, name):
            return super().path(name)

    media = tmp_path / "media"
    folder = media / "folder"
    folder.mkdir(parents=True)
    item = folder / "episode"
    item.touch()
    source = LocalMediaSource((SiteStorage if custom else FileSystemStorage)(location=media), pytest.fail)
    assert source.listdir("folder") == ([], ["episode"])
    if component == "file":
        fixture = tmp_path / "fixture"
        fixture.touch()
        item.unlink()
        item.symlink_to(fixture)
    else:
        folder.rename(tmp_path / "fixture")
        folder.symlink_to(tmp_path / "fixture", target_is_directory=True)
    with pytest.raises(OSError):
        source.open("folder/episode", "rb")
    with pytest.raises(OSError):
        source.size("folder/episode")


@pytest.mark.parametrize("command", ["media_backup", "media_restore"])
def test_writing_sync_reports_directory_link_created_after_listing(tmp_path, mocker, command):
    from django.core.files.storage import FileSystemStorage

    source = FileSystemStorage(location=tmp_path / "source")
    root = tmp_path / "source"
    queued = root / "queued"
    queued.mkdir(parents=True)
    (root / "episode").write_bytes(b"episode")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = StubOverwriteStorage()
    original_save = target.save

    def save(name, content):
        if name == "episode":
            queued.rmdir()
            queued.symlink_to(outside, target_is_directory=True)
        return original_save(name, content)

    mocker.patch.object(target, "save", side_effect=save)
    pair = (source, target) if command == "media_backup" else (target, source)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=pair)
    output, errors = StringIO(), StringIO()
    call_command(command, stdout=output, stderr=errors)
    assert "copied=1 refreshed=0 unchanged=0 errors=0 skipped_links=1" in output.getvalue()
    assert "skipped linked media source queued" in errors.getvalue()


def test_local_source_missing_directory_reports_partial_inventory(tmp_path, mocker):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands.storage_backend import sync_media_files

    source = FileSystemStorage(location=tmp_path / "missing")
    errors = []
    result = sync_media_files(source, StubOverwriteStorage(), report_error=errors.append)
    assert result.errors == 1
    assert "incomplete storage inventory" in errors[0]


def test_local_source_uses_storage_methods_bound_to_the_instance(tmp_path):
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource

    (tmp_path / "episode").write_bytes(b"on disk")
    storage = FileSystemStorage(location=tmp_path)
    storage.open = lambda name, mode="rb": ContentFile(b"from backend", name=name)
    storage.size = lambda name: 12
    source = LocalMediaSource(storage, pytest.fail)
    with source.open("episode") as handle:
        assert handle.read() == b"from backend"
    assert source.size("episode") == 12


def test_local_source_fallback_keeps_a_file_that_vanished_after_listing(tmp_path):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource

    class SiteStorage(FileSystemStorage):
        def listdir(self, path):
            listing = super().listdir(path)
            (tmp_path / "gone").unlink()
            return listing

    (tmp_path / "gone").touch()
    (tmp_path / "kept").touch()
    dirs, files = LocalMediaSource(SiteStorage(location=tmp_path), pytest.fail).listdir("")
    assert (dirs, sorted(files)) == ([], ["gone", "kept"])


def test_local_source_missing_queued_directory_is_an_incomplete_inventory(tmp_path):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource
    from cast.utils import StorageInventoryError

    with pytest.raises(StorageInventoryError, match="could not list local media directory"):
        LocalMediaSource(FileSystemStorage(location=tmp_path), pytest.fail).listdir("missing/child")


def test_sync_counts_a_linked_ancestor_once(tmp_path, mocker):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource
    from cast.management.commands.storage_backend import sync_media_files

    root = tmp_path / "source"
    for name in ("a", "b"):
        (root / "queued" / name).mkdir(parents=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    original = LocalMediaSource._listdir

    def listdir(self, path):
        if path in {"queued/a", "queued/b"} and not (root / "queued").is_symlink():
            (root / "queued" / "a").rmdir()
            (root / "queued" / "b").rmdir()
            (root / "queued").rmdir()
            (root / "queued").symlink_to(outside, target_is_directory=True)
        return original(self, path)

    mocker.patch.object(LocalMediaSource, "_listdir", autospec=True, side_effect=listdir)
    messages = []
    result = sync_media_files(FileSystemStorage(location=root), StubOverwriteStorage(), report_error=messages.append)
    assert (result.skipped_links, result.errors) == (1, 0)
    assert messages == ["skipped linked media source queued"]


def test_local_source_ignores_stock_methods_bound_to_another_storage(tmp_path):
    from django.core.files.storage import FileSystemStorage

    from cast.management.commands._local_media_source import LocalMediaSource

    for name, data in (("selected", b"selected"), ("other", b"other")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "episode").write_bytes(data)
    storage = FileSystemStorage(location=tmp_path / "selected")
    storage._open = FileSystemStorage(location=tmp_path / "other")._open
    with LocalMediaSource(storage, pytest.fail).open("episode") as handle:
        assert handle.read() == b"other"
