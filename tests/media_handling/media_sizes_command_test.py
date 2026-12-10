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


@pytest.mark.parametrize("args", [[], ["--top", "1"]])
@pytest.mark.parametrize("failure", ["listdir", "size"])
def test_storage_failure_leaves_no_output(production, tmp_path, mocker, capsys, failure, args):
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
        call_command("media_sizes", *args, stdout=output)
    assert len(calls) == 2
    assert output.getvalue() == ""
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "limit,expected", [(1, ["a.mp3 8 bytes"]), (9, ["a.mp3 8 bytes", "z.mp3 8 bytes", "tiny 3 bytes"])]
)
@pytest.mark.parametrize("names", [["z.mp3", "tiny", "a.mp3"], ["a.mp3", "tiny", "z.mp3"]])
def test_top_reports_unique_objects_and_full_totals(production, mocker, limit, expected, names):
    mocker.patch.object(production, "listdir", return_value=([], names + ["a.mp3"]))
    size = mocker.patch.object(production, "size", side_effect=lambda path: 3 if path == "tiny" else 8)
    output = StringIO()
    call_command("media_sizes", "--top", str(limit), stdout=output)
    lines = output.getvalue().splitlines()
    assert lines[:-5] == expected
    assert lines[-1].endswith("(19 bytes)")
    assert size.call_count == 3


@pytest.mark.parametrize("args", [["--top", "0"], ["--top", "-1"], ["--top", "abc"], ["--summary-only", "--top", "2"]])
def test_top_rejects_invalid_options_before_storage(settings, args):
    settings.STORAGES = {}
    with pytest.raises(CommandError, match="--top"):
        call_command("media_sizes", *args)


def test_top_rejects_summary_only_keyword_before_storage(settings):
    settings.STORAGES = {}
    with pytest.raises(CommandError, match="--top and --summary-only"):
        call_command("media_sizes", top=1, summary_only=True)


@pytest.mark.parametrize("args", [[], ["--summary-only"], ["--top", "1"]])
def test_prefix_scopes_listing_ranking_and_totals(production, tmp_path, mocker, args):
    folder = "audio/2026"
    for path, size in {
        f"{folder}/small.mp3": 3,
        f"{folder}/live/cover.jpg": 7,
        "audio/20260/large.mp3": 20,
        "video/largest.mp4": 30,
    }.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * size)
    (tmp_path / folder / "linked").symlink_to(tmp_path / "video", target_is_directory=True)
    (tmp_path / folder / "sibling.mp3").symlink_to(tmp_path / "audio/20260/large.mp3")
    listing = mocker.spy(production, "listdir")
    sizes = mocker.spy(production, "size")
    output = StringIO()
    call_command("media_sizes", "--prefix", folder, *args, stdout=output)
    assert [call.args[0] for call in listing.call_args_list] == [folder, f"{folder}/live"]
    assert [call.args[0] for call in sizes.call_args_list] == [f"{folder}/small.mp3", f"{folder}/live/cover.jpg"]
    lines = output.getvalue().splitlines()
    expected = []
    if not args:
        expected = [f"{folder}/small.mp3 {3 / MIB} MiB", f"{folder}/live/cover.jpg {7 / MIB} MiB"]
    elif "--top" in args:
        expected = [f"{folder}/live/cover.jpg 7 bytes"]
    assert lines[:-5] == [*expected, f"Directory: {folder}"]
    totals = {"video": 0, "image": 7, "audio": 3, "misc": 0, "total": 10}
    assert lines[-5:] == [f"{category} usage: {size / MIB} MiB ({size} bytes)" for category, size in totals.items()]


@pytest.mark.parametrize("prefix", ["", "/audio", "audio/", "audio//2026", "audio/.", "../audio", r"a\b", "a\x00b"])
def test_invalid_prefix_fails_before_storage(settings, prefix):
    settings.STORAGES = {}
    with pytest.raises(CommandError, match="invalid --prefix"):
        call_command("media_sizes", "--prefix", prefix)


@pytest.mark.parametrize("args", [[], ["--summary-only"], ["--top", "1"]])
def test_unknown_prefix_on_filesystem_reports_zero_totals(production, tmp_path, mocker, args):
    (tmp_path / "audio").mkdir()
    (tmp_path / "audio" / "episode.mp3").write_bytes(b"x")
    listing = mocker.spy(production, "listdir")
    output = StringIO()
    call_command("media_sizes", "--prefix", "audio/2026", *args, stdout=output)
    assert listing.call_count == 0
    assert output.getvalue().splitlines() == [
        "Directory: audio/2026",
        *(f"{category} usage: 0.0 MiB (0 bytes)" for category in ("video", "image", "audio", "misc", "total")),
    ]


def test_prefix_lookup_errors_other_than_missing_propagate(production, tmp_path, capsys):
    (tmp_path / "audio").write_bytes(b"not a directory")
    output = StringIO()
    with pytest.raises(NotADirectoryError):
        call_command("media_sizes", "--prefix", "audio/2026", stdout=output)
    assert output.getvalue() == ""
    assert capsys.readouterr().out == ""
