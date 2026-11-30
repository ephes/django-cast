import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
def build_tree(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("__init__.py", "build_frontend.sh", "publish_vite_assets.py", "check_asset_freshness.py"):
        source = SCRIPTS / name
        if source.exists():
            shutil.copy2(source, scripts / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text("#!/bin/sh\nexit 0\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")

    built = tmp_path / "src/cast/static/cast/vite"
    built.mkdir(parents=True)
    (built / "manifest.json").write_text('{"entry":{"file":"old.js","css":["old.css"]}}\n')
    (built / "old.js").write_bytes(b"old JS")
    (built / "old.css").write_bytes(b"old CSS")

    dist = tmp_path / "javascript/dist"
    (dist / ".vite").mkdir(parents=True)
    (dist / ".vite/manifest.json").write_text('{"entry":{"file":"new.js"}}')
    (dist / "new.js").write_bytes(b"new JS")
    return scripts / "build_frontend.sh", built, dist


def run_build(script):
    return subprocess.run(["bash", str(script)], capture_output=True, text=True)


def test_staging_failure_preserves_published_inventory_and_allows_retry(build_tree):
    script, built, dist = build_tree
    original = {file.name: file.read_bytes() for file in built.iterdir()}
    # Vite emits flat assets. A directory in dist makes the copy fail.
    invalid_output = dist / "unexpected-directory"
    invalid_output.mkdir()
    assert run_build(script).returncode != 0
    assert {file.name: file.read_bytes() for file in built.iterdir()} == original

    invalid_output.rmdir()
    result = run_build(script)
    assert result.returncode == 0, result.stderr
    assert json.loads((built / "manifest.json").read_text()) == {"entry": {"file": "new.js"}}
    assert {file.name for file in built.iterdir()} == {"manifest.json", "new.js"}


def test_changed_same_name_asset_cannot_replace_published_file(build_tree):
    script, built, dist = build_tree
    (dist / ".vite/manifest.json").write_text('{"entry":{"file":"old.js"}}')
    (dist / "new.js").rename(dist / "old.js")

    result = run_build(script)
    assert result.returncode != 0
    assert (built / "old.js").read_bytes() == b"old JS"
    assert json.loads((built / "manifest.json").read_text())["entry"]["css"] == ["old.css"]
