"""media_replace only cleans up staging keys it owns and verifies the requested key."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from cast.management.commands._media_storage import validate_media_stage_receipt
from tests.management_command_helpers import StubOverwriteStorage


@pytest.mark.parametrize("receipt_kind", ["live", "other stage", "tmp suffix", "compound suffix"])
def test_staging_cleanup_is_limited_to_requested_key_and_its_alias(mocker, receipt_kind):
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
    mocker.patch("cast.management.commands.media_replace.temporary_refresh_path", return_value=stage)
    original_save = target.save

    def save(name, content):
        if name == stage:
            original_save(name, content)
            if is_alias:
                target._files[receipt] = target._files[name]
                target._files[name] = b"concurrent writer"
            return receipt
        return original_save(name, content)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch("cast.management.commands.media_replace.get_production_storage", return_value=target)
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)
    errors = StringIO()

    if is_alias:
        call_command("media_replace", path, yes=True, stdout=StringIO(), stderr=errors)
        assert f"inspect {stage} for a possible conflicting object" in errors.getvalue()
        assert target._files == {path: b"replacement", stage: b"concurrent writer"}
        assert target.deleted == [receipt]
    else:
        with pytest.raises(CommandError):
            call_command("media_replace", path, yes=True, stdout=StringIO(), stderr=errors)
        assert f"unowned staging key {receipt}" in errors.getvalue()
        # An unowned receipt leaves the requested key's ownership unproven, so it is reported and kept.
        assert f"staging write to {stage} was not confirmed" in errors.getvalue()
        assert target._files == {path: b"original", receipt: b"unrelated", stage: b"replacement"}
        assert target.deleted == []


def test_replace_verifies_requested_key_when_backend_treats_alias_as_distinct(mocker):
    path = "./media.jpg"
    source = StubOverwriteStorage({path: b"replacement"})
    target = StubOverwriteStorage({path: b"original"})
    original_save = target.save

    def save(name, content):
        return original_save(name.removeprefix("./"), content)

    mocker.patch.object(target, "save", side_effect=save)
    mocker.patch("cast.management.commands.media_replace.FileSystemStorage", return_value=source)
    mocker.patch("cast.management.commands.media_replace.get_production_storage", return_value=target)
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError):
        call_command("media_replace", path, yes=True, stdout=output, stderr=errors)
    stage = target.saved[0]
    assert target._files == {path: b"original", "media.jpg": b"replacement", stage: b"replacement"}
    assert f"complete recovery copy retained at {stage}" in errors.getvalue()
    assert "replaced=0 skipped=0 errors=1" in output.getvalue()


def test_stage_receipt_accepts_the_normalized_key():
    # FileSystemStorage returns the requested key normalized.
    validate_media_stage_receipt("dir\\./media.jpg.tmp", "dir/media.jpg.tmp")
