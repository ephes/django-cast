from io import StringIO

import pytest
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command


@pytest.mark.parametrize("layout", ["same", "backup_inside", "production_inside", "symlink", "case_alias"])
@pytest.mark.parametrize(
    "command,options",
    [
        ("media_backup", {}),
        ("media_backup", {"dry_run": True, "refresh_changed": True}),
        ("media_restore", {}),
        ("media_restore", {"dry_run": True}),
        ("media_restore", {"key": ["episode"]}),
    ],
)
def test_overlapping_local_roots_stop_before_access(tmp_path, mocker, layout, command, options):
    production = backup = tmp_path / "media"
    production.mkdir()
    if layout == "backup_inside":
        backup = production / "backup"
    elif layout == "production_inside":
        production = backup / "production"
    elif layout == "symlink":
        backup = tmp_path / "alias"
        backup.symlink_to(production, target_is_directory=True)
    elif layout == "case_alias":
        backup = tmp_path / "MEDIA"
        if not backup.exists():
            pytest.skip("case-sensitive filesystem")

    storages = FileSystemStorage(production), FileSystemStorage(backup)
    mocker.patch(f"cast.management.commands.{command}.get_production_and_backup_storage", return_value=storages)
    inventory = mocker.patch("cast.management.commands.storage_backend.storage_walk_paths")
    lookup = mocker.patch("cast.management.commands.storage_backend.check_selected_source")
    with pytest.raises(CommandError, match="production and backup.*non-overlapping directories"):
        call_command(command, **options)
    inventory.assert_not_called()
    lookup.assert_not_called()


def test_similarly_named_local_roots_copy_once(tmp_path, mocker):
    production, backup = tmp_path / "media", tmp_path / "media-backup"
    production.mkdir()
    (production / "episode").write_bytes(b"audio")
    mocker.patch(
        "cast.management.commands.media_backup.get_production_and_backup_storage",
        return_value=(FileSystemStorage(production), FileSystemStorage(backup)),
    )
    output = StringIO()
    call_command("media_backup", stdout=output)
    assert "copied=1 refreshed=0 unchanged=0 errors=0" in output.getvalue()
    assert list(backup.iterdir()) == [backup / "episode"]
    assert (backup / "episode").read_bytes() == b"audio"
