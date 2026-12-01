import gzip
import json
import os
import random
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

from scripts import show_bundle_sizes as sizes

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/show_bundle_sizes.py"


@pytest.fixture
def inventory(tmp_path):
    vite = tmp_path / "src/cast/static/cast/vite"
    vite.mkdir(parents=True)
    manifest = {
        "b.ts": {"isEntry": True, "file": "b.js", "css": ["shared.css", "missing.css"]},
        "a.ts": {"isEntry": True, "file": "a.js", "css": ["./shared.css", "empty.css"]},
        "chunk": {"file": "chunk.js"},
        "ignored": None,
    }
    (vite / "manifest.json").write_text(json.dumps(manifest))
    for name, content in {
        "a.js": b"aaa",
        "b.js": b"bbbb",
        "shared.css": b"synthetic css" * 128,
        "empty.css": b"",
        "chunk.js": b"chunk",
    }.items():
        (vite / name).write_bytes(content)
    comments = tmp_path / "src/cast/static/fluent_comments/js/ajaxcomments.js"
    comments.parent.mkdir(parents=True)
    comments.write_bytes(b"comments")
    extra = tmp_path / "src/cast/static/cast/extra.js"
    extra.write_bytes(b"extra")
    return tmp_path


def test_inventory_and_plain_cli(inventory):
    vite = inventory / "src/cast/static/cast/vite"
    manifest, _ = sizes.load_manifest(vite / "manifest.json")
    rows, deferred, unresolved = sizes.vite_bundles(vite, manifest)
    assert not unresolved
    assert deferred == []
    assert [(row.label, row.kind, row.path.name) for row in rows] == [
        ("a.ts", "js", "a.js"),
        ("a.ts", "css", "shared.css"),
        ("a.ts", "css", "empty.css"),
        ("b.ts", "js", "b.js"),
        ("b.ts", "css", "shared.css"),
        ("b.ts", "css", "missing.css"),
    ]
    known = {row.path for row in [*rows, *sizes.comments_bundles(inventory)]}
    assert [row.path.name for row in sizes.static_js_bundles(inventory, known)] == ["extra.js"]
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(inventory), "--plain", "--include-static-js"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    missing_row = next(line for line in result.stdout.splitlines() if "missing.css" in line)
    assert missing_row.split()[-2:] == ["missing", "missing"]
    assert result.stdout.count("ajaxcomments.js") == 1
    assert "chunk.js" not in result.stdout
    assert "Unique Vite initial CSS total: 1.6 KiB raw / 0.1 KiB gzip" in result.stdout


def test_unique_totals_keep_attribution(inventory):
    vite = inventory / "src/cast/static/cast/vite"
    manifest, _ = sizes.load_manifest(vite / "manifest.json")
    initial, _, _ = sizes.vite_bundles(vite, manifest)
    rows = [sizes.measure(row) for row in initial]
    assert len([row for row in rows if row.path.name == "shared.css"]) == 2
    contents = [b"aaa", b"bbbb", b"synthetic css" * 128, b""]
    assert sizes.totals(rows) == (
        sum(map(len, contents)),
        sum(len(gzip.compress(content, compresslevel=9, mtime=0)) for content in contents),
    )
    assert sizes.totals(rows, kind="css") == (
        len(b"synthetic css" * 128),
        sum(len(gzip.compress(content, compresslevel=9, mtime=0)) for content in [b"synthetic css" * 128, b""]),
    )
    missing = next(row for row in rows if row.path.name == "missing.css")
    assert (missing.raw_bytes, missing.gzip_bytes) == (None, None)
    assert sizes.totals([missing]) == (0, 0)


@pytest.mark.parametrize("payload", ["[]", "null", "{", "42"])
def test_invalid_manifest_cli(tmp_path, payload):
    vite = tmp_path / "src/cast/static/cast/vite"
    vite.mkdir(parents=True)
    (vite / "manifest.json").write_text(payload)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(tmp_path), "--plain"], capture_output=True, text=True
    )
    assert result.returncode == 2
    assert result.stderr


def test_measure_streams_one_generation_after_path_replacement(tmp_path, monkeypatch):
    contents = random.Random(4).randbytes(3 * 1024 * 1024)
    asset = tmp_path / "entry.js"
    asset.write_bytes(contents)
    replacement = tmp_path / "replacement.js"
    replacement.write_bytes(b"new generation")
    open_path = Path.open
    opens = []

    class BoundedReader:
        def __init__(self, source):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.source.close()

        def fileno(self):
            return self.source.fileno()

        def read(self, size=-1):
            assert 0 < size < len(contents), "asset reads must be chunked"
            return self.source.read(size)

    def replacing_open(path, *args, **kwargs):
        stream = open_path(path, *args, **kwargs)
        if path != asset:
            return stream
        opens.append(path)
        replacement.replace(asset)
        return BoundedReader(stream)

    monkeypatch.setattr(Path, "open", replacing_open)
    measured = sizes.measure(sizes.Bundle("entry.ts", "js", asset))
    assert opens == [asset]
    assert measured.raw_bytes == len(contents)
    assert measured.gzip_bytes == len(gzip.compress(contents, compresslevel=9, mtime=0))
    assert asset.stat().st_size == len(b"new generation")


def test_measure_rejects_changed_descriptor_metadata(tmp_path, monkeypatch):
    asset = tmp_path / "entry.js"
    asset.write_bytes(b"original")
    fstat = os.fstat
    calls = 0

    def mutate_after_initial_stat(fd):
        nonlocal calls
        before = fstat(fd)
        calls += 1
        if calls == 1:
            with asset.open("ab") as output:
                output.write(b"modified")
        return before

    monkeypatch.setattr("os.fstat", mutate_after_initial_stat)
    with pytest.raises(ValueError, match="changed while measuring"):
        sizes.measure(sizes.Bundle("entry.ts", "js", asset))


def test_report_measures_shared_sidecar_once_per_invocation(inventory, monkeypatch, capsys):
    vite = inventory / "src/cast/static/cast/vite"
    (vite / "nested").mkdir()
    manifest = {
        f"entry{i}.ts": {"isEntry": True, "file": "a.js", "css": ["nested/../shared.css" if i % 2 else "shared.css"]}
        for i in range(10)
    }
    (vite / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "--repo-root", str(inventory), "--plain"])
    original = sizes.measure_file
    measured = []

    def count_measurements(path):
        measured.append(path.name)
        return original(path)

    monkeypatch.setattr(sizes, "measure_file", count_measurements)
    for content in (b"synthetic css" * 128, b"b" * 4096):
        (vite / "shared.css").write_bytes(content)
        measured.clear()
        sizes.main()
        report = capsys.readouterr().out
        assert measured.count("shared.css") == 1
        assert sum("shared.css" in line for line in report.splitlines()) == 10
        gzip_bytes = len(gzip.compress(content, compresslevel=9, mtime=0))
        assert (
            f"Unique Vite initial CSS total: {len(content) / 1024:.1f} KiB raw / {gzip_bytes / 1024:.1f} KiB gzip"
            in report
        )


def test_static_and_dynamic_imports_count_shared_chunks_once(inventory, monkeypatch, capsys):
    vite = inventory / "src/cast/static/cast/vite"
    manifest = {
        "a.ts": {"isEntry": True, "file": "a.js", "imports": ["shared"], "dynamicImports": ["lazy", "shared"]},
        "b.ts": {"isEntry": True, "file": "b.js", "imports": ["shared"]},
        "shared": {"file": "chunk.js", "imports": ["a.ts"], "css": ["shared.css"]},
        "lazy": {"file": "lazy.js", "imports": ["shared", "lazy-helper"], "css": ["shared.css"]},
        "lazy-helper": {"file": "helper.js", "dynamicImports": ["lazy"]},
    }
    (vite / "manifest.json").write_text(json.dumps(manifest))
    (vite / "lazy.js").write_bytes(b"L" * 2048)
    (vite / "helper.js").write_bytes(b"H" * 1024)
    (vite / "chunk.js").write_bytes(b"S" * 1024)

    original = sizes.measure_file
    measured = []

    def count_measurements(path):
        measured.append(path.name)
        return original(path)

    monkeypatch.setattr(sizes, "measure_file", count_measurements)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--repo-root", str(inventory), "--plain", "--include-static-js"])
    sizes.main()
    output = capsys.readouterr().out
    assert "Unique Vite initial JS total: 1.0 KiB raw" in output
    assert "Unique Vite deferred JS total: 3.0 KiB raw" in output
    assert "Unique Vite deferred CSS total: 0.0 KiB raw" in output
    assert "Unique built JS total: 4.0 KiB raw" in output
    assert measured.count("chunk.js") == measured.count("shared.css") == measured.count("helper.js") == 1


def test_dense_vite_imports_queue_shared_chunks_once(tmp_path, monkeypatch):
    width = 24
    initial_parents = [f"initial-parent-{i}" for i in range(width)]
    deferred_parents = [f"deferred-parent-{i}" for i in range(width)]
    initial_leaves = [f"initial-leaf-{i}" for i in range(width)]
    deferred_leaves = [f"deferred-leaf-{i}" for i in range(width)]
    manifest = {
        "entry": {
            "file": "entry.js",
            "isEntry": True,
            "imports": initial_parents,
            "dynamicImports": [initial_leaves[0], *deferred_parents],
        },
        **{key: {"file": f"{key}.js", "imports": initial_leaves} for key in initial_parents},
        **{key: {"file": f"{key}.js", "imports": [*initial_leaves, *deferred_leaves]} for key in deferred_parents},
        **{key: {"file": f"{key}.js"} for key in [*initial_leaves, *deferred_leaves]},
    }
    queue_sizes = []

    class TrackingDeque(deque):
        def append(self, item):
            super().append(item)
            queue_sizes.append(len(self))

    monkeypatch.setattr(sizes, "deque", TrackingDeque)
    initial, deferred, unresolved = sizes.vite_bundles(tmp_path, manifest)

    assert not unresolved
    assert [bundle.label for bundle in initial] == ["entry", *initial_parents, *initial_leaves]
    assert [bundle.label for bundle in deferred] == [*deferred_parents, *deferred_leaves]
    assert max(queue_sizes) <= 2 * width


def test_report_flags_dangling_manifest_imports(inventory):
    vite = inventory / "src/cast/static/cast/vite"
    manifest_path = vite / "manifest.json"
    manifest = {"a.ts": {"isEntry": True, "file": "a.js", "imports": ["shared"], "dynamicImports": ["lazy"]}}
    command = [sys.executable, str(SCRIPT), "--repo-root", str(inventory), "--plain"]
    manifest_path.write_text(json.dumps(manifest))
    incomplete = subprocess.run(command, capture_output=True, text=True)
    assert incomplete.returncode == 2
    assert "Incomplete Vite measurement" in incomplete.stderr
    assert "initial import 'shared' referenced by 'a.ts'" in incomplete.stderr
    assert "deferred import 'lazy' referenced by 'a.ts'" in incomplete.stderr
    assert "Unique Vite initial JS total: 0.0 KiB raw" in incomplete.stdout
    assert "Vite totals are incomplete" in incomplete.stdout

    manifest.update({"shared": {"file": "chunk.js"}, "lazy": {"file": "lazy.js", "imports": ["shared"]}})
    manifest_path.write_text(json.dumps(manifest))
    (vite / "chunk.js").write_bytes(b"S" * 1024)
    (vite / "lazy.js").write_bytes(b"L" * 2048)
    complete = subprocess.run(command, capture_output=True, text=True)
    assert complete.returncode == 0
    assert complete.stderr == ""
    assert "Unique Vite initial JS total: 1.0 KiB raw" in complete.stdout
    assert "Unique Vite deferred JS total: 2.0 KiB raw" in complete.stdout


@pytest.mark.parametrize("manifest_change", ["replace", "rewrite", "remove"])
def test_report_rejects_manifest_change_during_measurement(inventory, monkeypatch, capsys, manifest_change):
    vite = inventory / "src/cast/static/cast/vite"
    manifest_path = vite / "manifest.json"
    replacement = vite / "replacement.json"
    next_manifest = json.dumps({"c.ts": {"isEntry": True, "file": "c.js"}})
    replacement.write_text(next_manifest)
    (vite / "c.js").write_bytes(b"C" * 2048)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--repo-root", str(inventory), "--plain"])
    measure_file = sizes.measure_file
    measured = []

    def change_manifest_after_first_asset(path):
        result = measure_file(path)
        measured.append(path.name)
        if len(measured) == 1:
            if manifest_change == "replace":
                replacement.replace(manifest_path)
            elif manifest_change == "rewrite":
                manifest_path.write_text(next_manifest)
            else:
                manifest_path.unlink()
            (vite / "b.js").unlink()
        return result

    monkeypatch.setattr(sizes, "measure_file", change_manifest_after_first_asset)
    with pytest.raises(SystemExit) as error:
        sizes.main()
    assert measured[0] == "a.js"
    assert error.value.code == 2
    report = capsys.readouterr()
    assert report.out == ""
    assert "Vite manifest changed during measurement" in report.err

    if manifest_change == "remove":
        replacement.replace(manifest_path)
    sizes.main()
    report = capsys.readouterr()
    assert report.err == ""
    assert "Unique Vite initial JS total: 2.0 KiB raw" in report.out
    assert "c.js" in report.out
    assert "a.js" not in report.out and "b.js" not in report.out


@pytest.mark.parametrize("asset_change", ["replace", "remove"])
def test_report_rejects_asset_change_after_measurement(inventory, monkeypatch, capsys, asset_change):
    comments = sizes.comments_bundles(inventory)[0].path
    replacement = comments.with_suffix(".new")
    replacement.write_bytes(b"replaced")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--repo-root", str(inventory), "--plain", "--include-static-js"])
    measure_file = sizes.measure_file

    def change_comments_while_measuring_extra(path):
        if path.name == "extra.js":
            if asset_change == "replace":
                replacement.replace(comments)
            else:
                comments.unlink()
        return measure_file(path)

    monkeypatch.setattr(sizes, "measure_file", change_comments_while_measuring_extra)
    with pytest.raises(SystemExit) as error:
        sizes.main()
    assert error.value.code == 2
    report = capsys.readouterr()
    assert report.out == ""
    assert f"Asset changed during measurement: {comments}" in report.err
    assert "Rerun after the build finishes." in report.err


def test_measure_limits_reads_to_initial_size_plus_probe(tmp_path, monkeypatch):
    asset = tmp_path / "entry.js"
    contents = b"original"
    asset.write_bytes(contents)
    original_open = Path.open
    bytes_requested = 0

    class GrowingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            nonlocal bytes_requested
            bytes_requested += size
            assert bytes_requested <= len(contents) + 1, "read exceeded admitted size plus one probe"
            with original_open(asset, "ab") as writer:
                writer.write(b"new bytes")
            return self.stream.read(size)

    def open_asset(path, *args, **kwargs):
        return GrowingReader(original_open(path, *args, **kwargs))

    monkeypatch.setattr(Path, "open", open_asset)
    with pytest.raises(ValueError, match="changed while measuring"):
        sizes.measure_file(asset)
    assert bytes_requested == len(contents) + 1


def test_measure_rejects_same_size_edit_with_restored_mtime(tmp_path, monkeypatch):
    asset = tmp_path / "entry.js"
    asset.write_bytes(b"original")
    # Fix mtime while the descriptor's change time is free to advance.
    os.utime(asset, ns=(1_000_000_000, 1_000_000_000))
    fstat = os.fstat
    first = True

    def edit_after_initial_stat(fd):
        nonlocal first
        before = fstat(fd)
        if first:
            first = False
            asset.write_bytes(b"replaced")
            os.utime(asset, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert asset.stat().st_ctime_ns != before.st_ctime_ns
        return before

    monkeypatch.setattr(os, "fstat", edit_after_initial_stat)
    with pytest.raises(ValueError, match="changed while measuring"):
        sizes.measure_file(asset)
