from io import StringIO

import pytest
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command

from cast.models import Audio, Video, VideoRendition
from tests.management_command_helpers import StubOverwriteStorage
from tests.preview_image_app.models import PreviewImage, PreviewRendition

STORAGES = "cast.management.commands.media_missing.storages"


def test_shared_missing_key(user, mocker):
    key = "cast_audio/It's Über time.mp3"
    first, second = Audio.objects.bulk_create([Audio(user=user, mp3=key, opus=""), Audio(user=user, mp3=key)])
    production, backup = StubOverwriteStorage(), StubOverwriteStorage({key: b"audio"})
    mocker.patch(STORAGES, {"production": production, "backup": backup})
    checks = [mocker.spy(store, "exists") for store in (production, backup)]
    output = StringIO()
    call_command("media_missing", "--check-backup", stdout=output)
    report = output.getvalue()
    for audio in (first, second):
        assert f"cast.Audio id={audio.pk} field=mp3" in report
    for check in checks:
        check.assert_called_once_with(key)
    assert "keys=1 missing=1 backup_hits=1 errors=0" in report
    assert f"backup has {key!r}" in report
    for store in (production, backup):
        assert not (store.opened or store.saved or store.deleted)


def test_configured_original_only(image, user, settings, mocker):
    settings.WAGTAILIMAGES_IMAGE_MODEL = "preview_image_app.PreviewImage"
    custom = PreviewImage.objects.create(
        collection_id=image.collection_id, title="Custom", file="original.jpg", poster="extra", width=1, height=1
    )
    PreviewRendition.objects.create(image=custom, file="thumb.jpg", width=1, height=1, filter_spec="original")
    Audio.objects.bulk_create([Audio(user=user, m4a="audio")])
    store = StubOverwriteStorage()
    check = mocker.spy(store, "exists")
    mocker.patch(STORAGES, {"production": store})
    output = StringIO()
    call_command("media_missing", "--type", "image", stdout=output)
    check.assert_called_once_with("original.jpg")
    assert f"preview_image_app.PreviewImage id={custom.pk} field=file" in output.getvalue()


def test_video_and_missing_backup_object(user, mocker):
    (video,) = Video.objects.bulk_create([Video(user=user, original="movie", poster="poster")])
    production, backup = StubOverwriteStorage({"movie": b"movie"}), StubOverwriteStorage()
    check = mocker.spy(backup, "exists")
    mocker.patch(STORAGES, {"production": production, "backup": backup})
    output = StringIO()
    call_command("media_missing", type="video", check_backup=True, stdout=output)
    check.assert_called_once_with("poster")
    assert f"cast.Video id={video.pk} field=poster" in output.getvalue()
    assert "backup missing 'poster'" in output.getvalue()
    assert "backup has" not in output.getvalue()


def test_partial_report(user, mocker):
    (audio,) = Audio.objects.bulk_create(
        [Audio(user=user, mp3="timeout", m4a="unknown", oga="missing", opus="../bad")]
    )
    production, backup = StubOverwriteStorage(), StubOverwriteStorage({"missing": b"sound"})
    mocker.patch(STORAGES, {"production": production, "backup": backup})
    prod = mocker.patch.object(production, "exists", side_effect=[TimeoutError("private"), False, False])
    back = mocker.patch.object(backup, "exists", side_effect=[TimeoutError("private"), True])
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match="incomplete"):
        call_command("media_missing", type="audio", check_backup=True, stdout=output, stderr=errors)
    assert [c.args for c in prod.call_args_list] == [("timeout",), ("unknown",), ("missing",)]
    assert [c.args for c in back.call_args_list] == [("unknown",), ("missing",)]
    assert f"cast.Audio id={audio.pk} field=mp3" in errors.getvalue()
    assert "production unknown (TimeoutError) 'timeout'" in errors.getvalue()
    assert "backup unknown 'unknown' (TimeoutError)" in errors.getvalue()
    assert "private" not in errors.getvalue()
    assert "timeout" not in output.getvalue()
    assert output.getvalue().count("backup has") == 1
    assert "keys=4 missing=2 backup_hits=1 errors=3" in output.getvalue()


def test_local_files(user, tmp_path, mocker):
    (tmp_path / "present").write_bytes(b"ok")
    (tmp_path / "directory").mkdir()
    Audio.objects.bulk_create([Audio(user=user, mp3="present", m4a="directory", oga="gone")])
    mocker.patch(STORAGES, {"production": FileSystemStorage(location=tmp_path)})
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match="incomplete"):
        call_command("media_missing", stdout=output, stderr=errors)
    assert "production missing 'gone'" in output.getvalue()
    assert "directory" in errors.getvalue()
    assert "keys=3 missing=1 backup_hits=0 errors=1" in output.getvalue()


def test_local_backup_holds_regular_files(user, tmp_path, mocker):
    (tmp_path / "exact.mp3").write_bytes(b"ok")
    (tmp_path / "linked.mp3").symlink_to(tmp_path / "exact.mp3")
    Audio.objects.bulk_create([Audio(user=user, mp3="gone.mp3", m4a="exact.mp3", oga="linked.mp3")])
    backup = FileSystemStorage(location=tmp_path)
    mocker.patch(STORAGES, {"production": StubOverwriteStorage(), "backup": backup})
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match="incomplete"):
        call_command("media_missing", type="audio", check_backup=True, stdout=output, stderr=errors)
    assert "backup missing 'gone.mp3'" in output.getvalue()
    assert "backup has 'exact.mp3'" in output.getvalue()
    assert "backup unknown 'linked.mp3' (ValueError)" in errors.getvalue()
    assert "keys=3 missing=3 backup_hits=1 errors=1" in output.getvalue()


def test_reserved_staging_key_is_never_looked_up(user, mocker):
    key = "cast_audio/episode.mp3.Django-Cast-Refresh-" + "A" * 32 + ".tmp"
    Audio.objects.bulk_create([Audio(user=user, mp3=key)])
    production = StubOverwriteStorage()
    check = mocker.spy(production, "exists")
    mocker.patch(STORAGES, {"production": production})
    errors = StringIO()
    with pytest.raises(CommandError, match="incomplete"):
        call_command("media_missing", type="audio", stdout=StringIO(), stderr=errors)
    check.assert_not_called()
    assert f"production unknown (ValueError) {key!r}" in errors.getvalue()


def test_local_subclass_keeps_its_own_lookup(user, tmp_path, mocker):
    class RemoteStorage(FileSystemStorage):
        def exists(self, name):
            raise TimeoutError

    Audio.objects.bulk_create([Audio(user=user, mp3="gone")])
    mocker.patch(STORAGES, {"production": RemoteStorage(location=tmp_path)})
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError, match="incomplete"):
        call_command("media_missing", stdout=output, stderr=errors)
    assert "production unknown (TimeoutError) 'gone'" in errors.getvalue()
    assert "missing=0" in output.getvalue()


def test_backup_lookup_failures_are_not_misses(user, tmp_path, mocker):
    Audio.objects.bulk_create([Audio(user=user, mp3="gone")])
    broken = StubOverwriteStorage()
    mocker.patch.object(broken, "exists", side_effect=FileNotFoundError("index"))
    for backup in (broken, FileSystemStorage(location=tmp_path / "unmounted")):
        mocker.patch(STORAGES, {"production": StubOverwriteStorage(), "backup": backup})
        output, errors = StringIO(), StringIO()
        with pytest.raises(CommandError, match="incomplete"):
            call_command("media_missing", check_backup=True, stdout=output, stderr=errors)
        assert "backup unknown 'gone' (FileNotFoundError)" in errors.getvalue()
        assert "backup missing" not in output.getvalue()


def test_invalid_options(mocker):
    mocker.patch(STORAGES, {"production": StubOverwriteStorage()})
    with pytest.raises(CommandError, match="--type"):
        call_command("media_missing", type="other")
    with pytest.raises(CommandError, match="Cannot resolve"):
        call_command("media_missing", check_backup=True)


def test_converted_videos_are_checked(user, mocker):
    (video,) = Video.objects.bulk_create([Video(user=user, original="movie")])
    rendition = VideoRendition.objects.create(video=video, source_name="movie", file="cast_videos/web/a.mp4")
    mocker.patch(STORAGES, {"production": StubOverwriteStorage({"movie": b"movie"})})
    output = StringIO()
    call_command("media_missing", "--type", "video", stdout=output)
    assert f"cast.VideoRendition id={rendition.pk} field=file" in output.getvalue()
