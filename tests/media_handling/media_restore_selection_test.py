"""A targeted restore addresses backup keys without enumerating either storage."""

from io import StringIO

import pytest
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command

from tests.management_command_helpers import StubOverwriteStorage

STORAGE_PAIR = "cast.management.commands.media_restore.get_production_and_backup_storage"


def test_restore_one_exact_key(mocker):
    key = "audio/Über den See.mp3"
    source = StubOverwriteStorage({key: b"episode", key + ".old": b"old"})
    target = StubOverwriteStorage()
    mocker.patch(STORAGE_PAIR, return_value=(target, source))
    for storage in (source, target):
        mocker.patch.object(storage, "listdir", side_effect=AssertionError("unexpected listdir"))

    output = StringIO()
    call_command("media_restore", "--key", key, "--key", key, "--dry-run", stdout=output)
    assert "planned=1 unchanged=0 errors=0" in output.getvalue()
    assert source.opened == [key]
    assert target.saved == []
    call_command("media_restore", key=key, stdout=output)
    assert "copied=1 refreshed=0 unchanged=0 errors=0" in output.getvalue()
    assert target._files == {key: b"episode"}


@pytest.mark.parametrize("dry_run", [True, False])
def test_restore_selected_partial_failure(mocker, dry_run):
    source = StubOverwriteStorage({"present": b"old", "new": b"new", "unselected": b"other"})
    target = StubOverwriteStorage({"present": b"current", "unknown": b"target only"})
    mocker.patch(STORAGE_PAIR, return_value=(target, source))
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError) as failure:
        call_command("media_restore", key=["unknown", "present", "new"], dry_run=dry_run, stdout=output, stderr=errors)
    assert failure.value.returncode == 1
    assert "backup key does not exist: unknown" in errors.getvalue()
    expected = "planned=1" if dry_run else "copied=1 refreshed=0"
    assert f"{expected} unchanged=1 errors=1" in output.getvalue()
    files = {"present": b"current", "unknown": b"target only"}
    if not dry_run:
        files["new"] = b"new"
    assert target._files == files


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/abs",
        "a/",
        "a//b",
        "../x",
        "a/./b",
        "a\\b",
        "a\x00b",
        1,
        "a.django-cast-refresh-" + "0" * 32 + ".tmp",
        "a.django-cast-replace-" + "0" * 32 + "_x.tmp",
    ],
)
def test_restore_rejects_entire_invalid_selection(mocker, key):
    source = StubOverwriteStorage({"valid": b"valid"})
    target = StubOverwriteStorage()
    mocker.patch(STORAGE_PAIR, return_value=(target, source))
    exists = mocker.spy(source, "exists")
    with pytest.raises(CommandError, match="--key|Reserved"):
        call_command("media_restore", key=["valid", key])
    exists.assert_not_called()
    assert not target.saved


def test_restore_selected_local_files(tmp_path, mocker):
    root = tmp_path / "backup"
    root.mkdir()
    (root / "good").write_bytes(b"good")
    (root / "directory").mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "file-link").symlink_to(root / "good")
    target = StubOverwriteStorage()
    mocker.patch(STORAGE_PAIR, return_value=(target, FileSystemStorage(location=root)))
    errors = StringIO()
    with pytest.raises(CommandError, match=r"3 path\(s\)"):
        call_command("media_restore", key=["link/other", "file-link", "directory", "good"], stderr=errors)
    assert "linked backup path: link/other" in errors.getvalue()
    assert "linked backup path: file-link" in errors.getvalue()
    assert "not a regular backup file" in errors.getvalue()
    assert target._files == {"good": b"good"}


@pytest.mark.parametrize("key", [17, "A.DJANGO-CAST-REFRESH-" + "0" * 32 + ".TMP"])
def test_restore_rejects_selection_before_resolving_storages(mocker, key):
    storages = mocker.patch(STORAGE_PAIR, side_effect=AssertionError("storages resolved"))
    with pytest.raises(CommandError, match="--key|Reserved"):
        call_command("media_restore", key=key)
    storages.assert_not_called()


def test_local_source_refuses_a_fifo_without_blocking(tmp_path):
    import os

    from cast.management.commands._local_media_source import LocalMediaSource

    os.mkfifo(tmp_path / "episode")
    with pytest.raises(OSError, match="non-regular"):
        LocalMediaSource(FileSystemStorage(location=tmp_path), pytest.fail).open("episode")
