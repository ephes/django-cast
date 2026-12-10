"""Synthetic storage publication and cleanup failures retain owned boundaries."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from cast.management.commands.storage_backend import refresh_existing_file, remove_staged_copies
from tests.management_command_helpers import StubOverwriteStorage


@pytest.mark.parametrize("mode", ["backup", "refresh", "restore"])
@pytest.mark.parametrize("saved_alternate", [True, False])
def test_missing_copy_requires_exact_name_and_keeps_concurrent_writer(mocker, mode, saved_alternate):
    source = StubOverwriteStorage({"media.jpg": b"source"})
    target = StubOverwriteStorage({"unrelated.jpg": b"unrelated"})
    original_save = target.save

    def renamed_save(name, content):
        if name != "media.jpg":
            return original_save(name, content)
        target._files[name] = b"concurrent writer"
        if saved_alternate:
            return original_save("media_other.jpg", content)
        return "media_other.jpg"

    mocker.patch.object(target, "save", side_effect=renamed_save)
    command = "media_restore" if mode == "restore" else "media_backup"
    storages = (target, source) if mode == "restore" else (source, target)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=storages)
    output, errors = StringIO(), StringIO()
    options = {"refresh_changed": True} if mode == "refresh" else {}
    with pytest.raises(CommandError):
        call_command(command, stdout=output, stderr=errors, **options)
    assert target._files == {"media.jpg": b"concurrent writer", "unrelated.jpg": b"unrelated"}
    assert [name for name in target.deleted if ".django-cast-refresh-" not in name] == (
        ["media_other.jpg"] if saved_alternate else []
    )
    assert len(target.deleted) == 1 + int(saved_alternate)
    assert "copied=0 refreshed=0 unchanged=0 errors=1" in output.getvalue()
    assert "media_other.jpg" in errors.getvalue()


@pytest.mark.parametrize("both_fail", [False, True])
def test_staging_cleanup_attempts_all_keys_and_reports_all_failures(mocker, both_fail):
    storage = StubOverwriteStorage({"a.tmp": b"a", "b.tmp": b"b"})
    original_delete = storage.delete
    attempted = []

    def delete(name):
        attempted.append(name)
        if name == "a.tmp" or both_fail:
            raise OSError("denied")
        original_delete(name)

    mocker.patch.object(storage, "delete", side_effect=delete)
    with pytest.raises(RuntimeError) as error:
        remove_staged_copies(storage, {"a.tmp", "b.tmp"})
    assert attempted == ["a.tmp", "b.tmp"]
    assert "a.tmp" in str(error.value)
    assert ("b.tmp" in str(error.value)) == both_fail
    assert storage._files == ({"a.tmp": b"a", "b.tmp": b"b"} if both_fail else {"a.tmp": b"a"})


@pytest.mark.parametrize("through_command", [False, True])
def test_refresh_preserves_publication_error_and_logs_cleanup_leftover(mocker, caplog, through_command):
    source = StubOverwriteStorage({"media.jpg": b"new"})
    target = StubOverwriteStorage({"media.jpg": b"original"})
    requested = "media.jpg.django-cast-refresh-" + "a" * 32 + ".tmp"
    returned = requested[:-4] + "_alternate.tmp"
    mocker.patch("cast.management.commands.storage_backend.temporary_refresh_path", return_value=requested)
    original_delete = target.delete
    attempted = []

    def save(name, content):
        if name == requested:
            target._files[requested] = b"partial"
            target._files[returned] = content.read()
            return returned
        raise OSError("primary publication failure")

    def delete(name):
        attempted.append(name)
        if name == requested:
            raise OSError("cleanup denied")
        original_delete(name)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch.object(target, "delete", side_effect=delete)
    if through_command:
        mocker.patch(
            "cast.management.commands.media_backup.get_production_and_backup_storage", return_value=(source, target)
        )
        errors = StringIO()
        with pytest.raises(CommandError):
            call_command("media_backup", refresh_changed=True, stdout=StringIO(), stderr=errors)
        assert "primary publication failure" in errors.getvalue()
        assert requested in errors.getvalue()
        assert "cleanup denied" in errors.getvalue()
    else:
        with pytest.raises(OSError, match="primary publication failure") as error:
            refresh_existing_file(source, target, "media.jpg")
        assert requested in " ".join(error.value.__notes__)
    assert attempted == [requested]
    assert target._files == {"media.jpg": b"original", requested: b"partial", returned: b"new"}
    assert requested in caplog.text
    assert "cleanup denied" in caplog.text


@pytest.mark.parametrize("mode", ["backup", "refresh", "restore"])
def test_nested_storage_keys_are_compared_with_portable_separators(mocker, mode):
    import ntpath
    from contextlib import contextmanager
    from types import SimpleNamespace

    from cast import utils

    # Simulate native Windows joins in the old walker without changing the host OS.
    mocker.patch.object(utils, "os", SimpleNamespace(path=ntpath), create=True)

    class PortableStorage(StubOverwriteStorage):
        def exists(self, name):
            return super().exists(name.replace("\\", "/"))

        def save(self, name, content):
            return super().save(name.replace("\\", "/"), content)

        def listdir(self, path):
            return (["album"], []) if not path else ([], ["photo.jpg"])

        @contextmanager
        def open(self, name, mode):
            with super().open(name.replace("\\", "/"), mode) as file:
                yield file

    source = PortableStorage({"album/photo.jpg": b"source"})
    target = PortableStorage()
    command = "media_restore" if mode == "restore" else "media_backup"
    pair = (target, source) if mode == "restore" else (source, target)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=pair)
    options = {"refresh_changed": True} if mode == "refresh" else {}
    call_command(command, stdout=StringIO(), **options)
    assert target._files == {"album/photo.jpg": b"source"}
    assert len(target.deleted) == 1
    assert ".django-cast-refresh-" in target.deleted[0]


@pytest.mark.parametrize("failure", ["exists", "delete"])
def test_renamed_copy_reports_leftover_when_cleanup_fails(mocker, failure):
    from cast.management.commands.storage_backend import copy_missing_file

    source = StubOverwriteStorage({"media.jpg": b"source"})
    target = StubOverwriteStorage()
    original_save = target.save
    mocker.patch.object(
        target,
        "save",
        side_effect=lambda name, content: original_save("alternate.jpg" if name == "media.jpg" else name, content),
    )
    original_operation = getattr(target, failure)

    def fail_on_alternate(name):
        if name == "alternate.jpg":
            raise OSError("cleanup denied")
        return original_operation(name)

    mocker.patch.object(target, failure, side_effect=fail_on_alternate)
    with pytest.raises(RuntimeError, match="alternate.jpg.*requested media.jpg.*cleanup denied"):
        copy_missing_file(source, target, "media.jpg")
    assert target._files == {"alternate.jpg": b"source"}


def test_inventory_refuses_literal_backslash_keys():
    from cast.management.commands.storage_backend import sync_media_files

    source = StubOverwriteStorage({"album\\photo.jpg": b"literal", "album/photo.jpg": b"slash"})
    target = StubOverwriteStorage()
    result = sync_media_files(source, target)
    assert target._files == {}
    assert result.copied == 0
    assert result.errors == 1


@pytest.mark.parametrize("failure", ["exists", "delete"])
def test_refresh_reports_generated_alternate_when_cleanup_fails(mocker, failure):
    source = StubOverwriteStorage({"media.jpg": b"new"})
    target = StubOverwriteStorage({"media.jpg": b"old"})
    original_save, original_operation = target.save, getattr(target, failure)

    def save(name, content):
        return original_save("alternate.jpg" if name == "media.jpg" else name, content)

    def fail_on_alternate(name):
        if name == "alternate.jpg":
            raise OSError("cleanup denied")
        return original_operation(name)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch.object(target, failure, side_effect=fail_on_alternate)
    with pytest.raises(RuntimeError, match="alternate.jpg.*media.jpg.*cleanup denied"):
        refresh_existing_file(source, target, "media.jpg")
    assert target._files == {"media.jpg": b"old", "alternate.jpg": b"new"}


@pytest.mark.parametrize("mode", ["truncated", "unreserved"])
def test_invalid_stage_aborts_before_publication(mocker, mode):
    source = StubOverwriteStorage({"media.jpg": b"complete bytes"})
    target = StubOverwriteStorage({"media.jpg": b"old"})
    original_save = target.save

    def save(name, content):
        if mode == "unreserved":
            name = "unexpected.tmp"
        result = original_save(name, content)
        if mode == "truncated":
            target._files[result] = b"partial"
        return result

    mocker.patch.object(target, "save", side_effect=save)
    with pytest.raises(RuntimeError, match="verification|unowned staging key"):
        refresh_existing_file(source, target, "media.jpg")
    expected_files = {"media.jpg": b"old"}
    if mode == "unreserved":
        expected_files["unexpected.tmp"] = b"complete bytes"
    assert target._files == expected_files


@pytest.mark.parametrize("publisher", ["replace", "refresh"])
@pytest.mark.parametrize("receipt_kind", ["live", "other stage", "tmp suffix", "compound suffix"])
def test_staging_cleanup_is_limited_to_requested_key_and_its_alias(mocker, publisher, receipt_kind):
    path = "folder/media.jpg"
    stage = f"{path}.django-cast-refresh-{'a' * 32}.tmp"
    receipt = {
        "live": "folder/other.jpg",
        "other stage": f"{path}.django-cast-refresh-{'b' * 32}.tmp",
        "tmp suffix": f"{stage.removesuffix('.tmp')}_Ab123.tmp",
        "compound suffix": stage.replace("media.jpg", "media_Ab123.jpg"),
    }[receipt_kind]
    is_alias = receipt_kind.endswith(" suffix")
    source = StubOverwriteStorage({path: b"replacement"})
    target = StubOverwriteStorage({path: b"original"})
    if not is_alias:
        target._files[receipt] = b"unrelated"
    module = "media_replace" if publisher == "replace" else "storage_backend"
    mocker.patch(f"cast.management.commands.{module}.temporary_refresh_path", return_value=stage)
    original_save = target.save

    def save(name, content):
        if name == stage:
            original_save(name, content)
            if is_alias:
                target._files[receipt] = target._files[name]
                if publisher == "replace":
                    target._files[name] = b"concurrent writer"
            return receipt
        return original_save(name, content)

    mocker.patch.object(target, "save", side_effect=save)
    errors = StringIO()
    if publisher == "replace":
        mocker.patch(
            "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(target, object())
        )
        mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)

        def publish():
            call_command("media_replace", path, yes=True, stdout=StringIO(), stderr=errors)

        expected_error = CommandError
    else:

        def publish():
            refresh_existing_file(source, target, path)

        expected_error = RuntimeError

    if is_alias:
        publish()
        if publisher == "replace":
            assert f"inspect {stage} for a possible conflicting object" in errors.getvalue()
            assert target._files == {path: b"replacement", stage: b"concurrent writer"}
            assert target.deleted == [receipt]
        else:
            assert target._files == {path: b"replacement"}
            assert set(target.deleted) == {stage, receipt}
    else:
        with pytest.raises(expected_error) as exc:
            publish()
        assert f"unowned staging key {receipt}" in errors.getvalue() + str(exc.value)
        if publisher == "replace":
            # An unowned receipt leaves the requested key's ownership unproven, so it is reported and kept.
            assert f"staging write to {stage} was not confirmed" in errors.getvalue()
            assert target._files == {path: b"original", receipt: b"unrelated", stage: b"replacement"}
            assert target.deleted == []
        else:
            assert target._files == {path: b"original", receipt: b"unrelated"}
            assert target.deleted == [stage]


def test_real_filesystem_keeps_complete_stage_after_partial_final_write(tmp_path):
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage

    source = FileSystemStorage(location=tmp_path / "source")

    class FailingStorage(FileSystemStorage):
        fail = False

        def _save(self, name, content):
            if self.fail and name == "video.mp4":
                with open(self.path(name), "wb") as output:
                    output.write(content.read(3))
                source.delete(name)
                raise OSError("synthetic partial filesystem write")
            return super()._save(name, content)

    target = FailingStorage(location=tmp_path / "target", allow_overwrite=True)
    source.save("video.mp4", ContentFile(b"complete synthetic new bytes"))
    target.save("video.mp4", ContentFile(b"old"))
    target.fail = True
    errors = []
    with pytest.raises(OSError, match="partial filesystem write"):
        refresh_existing_file(source, target, "video.mp4", report_error=errors.append)
    stages = list((tmp_path / "target").glob("*.tmp"))
    assert len(stages) == 1
    assert stages[0].read_bytes() == b"complete synthetic new bytes"
    assert stages[0].name in errors[0]
    assert not source.exists("video.mp4")


def test_renamed_missing_copy_reports_that_nothing_was_published():
    from cast.management.commands.storage_backend import sync_media_files
    from tests.management_command_helpers import StubOverwriteStorage

    class RenamingStorage(StubOverwriteStorage):
        def save(self, name, content):
            if ".django-cast-refresh-" in name:
                return super().save(name, content)
            return super().save(name + "_renamed", content)

    errors = []
    target = RenamingStorage()
    result = sync_media_files(StubOverwriteStorage({"media.jpg": b"abc"}), target, report_error=errors.append)
    assert result.errors == 1
    reported = "\n".join(errors)
    assert "nothing was published at the requested path" in reported
    assert "was removed" not in reported
    assert "media.jpg" not in target._files and "media.jpg_renamed" not in target._files
    # A missing copy keeps no recovery stage: an ordinary retry repairs it.
    assert target.staged() == []

    class StuckRenamingStorage(RenamingStorage):
        def delete(self, path):
            if path.endswith("_renamed"):
                raise OSError("synthetic delete refusal")
            super().delete(path)

    errors.clear()
    stuck = StuckRenamingStorage()
    result = sync_media_files(StubOverwriteStorage({"media.jpg": b"abc"}), stuck, report_error=errors.append)
    assert result.errors == 1
    reported = "\n".join(errors)
    assert "could not remove generated copy media.jpg_renamed" in reported
    assert "synthetic delete refusal" in reported
    assert "was removed" not in reported


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("failure", ["short", "unreadable"])
def test_same_name_save_must_verify_final_bytes_before_removing_stage(mocker, missing, failure):
    name = "media.jpg"
    data = b"complete synthetic bytes"
    source = StubOverwriteStorage({name: data})
    target = StubOverwriteStorage({} if missing else {name: b"old"})
    original_save, original_open = target.save, target.open

    def save(path, content):
        saved = original_save(path, content)
        if path == name and failure == "short":
            target._files[path] = target._files[path][:3]
        return saved

    def open_file(path, mode):
        if path == name and path in target.saved and failure == "unreadable":
            raise OSError("synthetic final read failure")
        return original_open(path, mode)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch.object(target, "open", side_effect=open_file)
    mocker.patch(
        "cast.management.commands.media_backup.get_production_and_backup_storage", return_value=(source, target)
    )
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError):
        call_command("media_backup", refresh_changed=not missing, stdout=output, stderr=errors)
    assert "copied=0 refreshed=0 unchanged=0 errors=1" in output.getvalue()
    assert target.exists(name) is not missing
    if missing:
        # The source is intact: an ordinary retry repairs it, so no stage is kept.
        assert target.staged() == []
        assert "recovery copy" not in errors.getvalue()
    else:
        [stage] = target.staged()
        assert target._files[stage] == data
        assert f"complete recovery copy retained at {stage}" in errors.getvalue()
    assert (
        "failed content verification" if failure == "short" else "synthetic final read failure"
    ) in errors.getvalue()


def test_replace_verifies_requested_key_when_backend_treats_alias_as_distinct(mocker):
    path = "./media.jpg"
    source = StubOverwriteStorage({path: b"replacement"})
    target = StubOverwriteStorage({path: b"original"})
    original_save = target.save

    def save(name, content):
        return original_save(name.removeprefix("./"), content)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)
    mocker.patch(
        "cast.management.commands.media_replace.get_production_and_backup_storage", return_value=(target, object())
    )
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError):
        call_command("media_replace", path, yes=True, stdout=output, stderr=errors)
    stage = target.saved[0]
    assert target._files == {path: b"original", "media.jpg": b"replacement", stage: b"replacement"}
    assert f"complete recovery copy retained at {stage}" in errors.getvalue()
    assert "replaced=0 skipped=0 errors=1" in output.getvalue()
