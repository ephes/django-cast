"""Read-only media reports against synthetic storage, without external services."""

from io import StringIO

import pytest
from django.core.files.storage import storages
from django.core.management import CommandError, call_command

MIB = 2**20


@pytest.fixture
def production(settings, tmp_path):
    settings.STORAGES = {
        "production": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path}}
    }
    return storages["production"]


@pytest.mark.parametrize("summary_only", [False, True])
def test_command_reports_usage_from_production_alone(production, tmp_path, mocker, summary_only):
    paths = {
        "nested/episode.MP3": MIB,
        "alternate.m4A": 1,
        "recording.oga": 2,
        "voice.Opus": 4,
        "film.MOV": 8,
        "clip.Mp4": 16,
        "cover.JPG": 32,
        "detail.JpEg": 64,
        "icon.PNG": 128,
        "notes.bin": 256,
        "mp3": 512,
    }
    (tmp_path / "nested").mkdir()
    for path, size in paths.items():
        with (tmp_path / path).open("wb") as file:
            file.truncate(size)
    size_lookup = mocker.spy(production, "size")
    listdir = mocker.spy(production, "listdir")
    for operation in ("open", "save", "delete"):
        mocker.patch.object(production, operation, side_effect=AssertionError(operation))
    output = StringIO()
    call_command("media_sizes", *(["--summary-only"] if summary_only else []), stdout=output)
    lines = output.getvalue().splitlines()
    assert sorted(call.args[0] for call in size_lookup.call_args_list) == sorted(paths)
    assert [call.args[0] for call in listdir.call_args_list] == ["", "nested"]
    if summary_only:
        assert len(lines) == 5
    else:
        assert sorted(lines[:-5]) == sorted(f"{path} {size / MIB} MiB" for path, size in paths.items())
    totals = {"video": 24, "image": 224, "audio": MIB + 7, "misc": 768, "total": sum(paths.values())}
    assert lines[-5:] == [f"{category} usage: {size / MIB} MiB ({size} bytes)" for category, size in totals.items()]


def test_empty_production(production):
    output = StringIO()
    call_command("media_sizes", stdout=output)
    assert output.getvalue().splitlines() == [
        f"{category} usage: 0.0 MiB (0 bytes)" for category in ("video", "image", "audio", "misc", "total")
    ]


def test_missing_production(settings):
    settings.STORAGES = {}
    with pytest.raises(CommandError, match="cannot resolve production storage"):
        call_command("media_sizes")


@pytest.mark.parametrize("failure", ["listdir", "size"])
def test_storage_failure_leaves_no_output(production, tmp_path, mocker, capsys, failure):
    (tmp_path / "nested").mkdir()
    (tmp_path / "episode.mp3").touch()
    (tmp_path / "nested" / "later.mp3").touch()
    original = getattr(production, failure)
    calls = []

    def fail_after_first_success(path):
        calls.append(path)
        if len(calls) > 1:
            raise OSError("storage unavailable")
        return original(path)

    mocker.patch.object(production, failure, side_effect=fail_after_first_success)
    output = StringIO()
    with pytest.raises(OSError, match="storage unavailable"):
        call_command("media_sizes", stdout=output)
    assert len(calls) == 2
    assert output.getvalue() == ""
    assert capsys.readouterr().out == ""
