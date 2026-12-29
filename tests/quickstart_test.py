import ast
import io
import os
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from cast import quickstart

DEVDATA_FIXTURE_FILES = {"test.m4a", "test.mp4", "test_video.mp4"}

QUICKSTART_TEMPLATE_FILES = {
    "base.html.template",
    "manage.py.template",
    "settings.py.template",
    "urls.py.template",
    "wsgi.py.template",
}


def generate_quickstart_project(tmp_path: Path, project_name: str = "mysite") -> Path:
    (tmp_path / project_name).mkdir()
    quickstart.create_project_structure(project_name, tmp_path)
    quickstart.create_settings_file(project_name, tmp_path)
    quickstart.create_urls_file(project_name, tmp_path)
    quickstart.create_wsgi_file(project_name, tmp_path)
    quickstart.create_manage_py(project_name, tmp_path)
    quickstart.create_base_template(project_name, tmp_path)
    return tmp_path / project_name


def test_quickstart_templates_are_packaged():
    assert quickstart.render_quickstart_template(
        "settings.py.template", project_name="mysite", secret_key="known-secret"
    ).startswith('"""\nDjango settings for mysite project.')


def test_quickstart_templates_and_catalogs_are_in_built_distributions(tmp_path):
    dist_dir = tmp_path / "dist"
    result = subprocess.run(
        ["uv", "build", "--sdist", "--wheel", "--out-dir", str(dist_dir)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout

    wheel = next(dist_dir.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        wheel_templates = {
            Path(name).name
            for name in archive.namelist()
            if name.startswith("cast/quickstart_templates/") and Path(name).name in QUICKSTART_TEMPLATE_FILES
        }
    assert wheel_templates == QUICKSTART_TEMPLATE_FILES
    with zipfile.ZipFile(wheel) as archive:
        wheel_fixtures = {Path(name).name for name in archive.namelist() if name.startswith("cast/devdata_fixtures/")}
    assert DEVDATA_FIXTURE_FILES <= wheel_fixtures
    with zipfile.ZipFile(wheel) as archive:
        # The compiled catalog ships, so installed sites get German texts without compilemessages.
        assert "cast/locale/de/LC_MESSAGES/django.mo" in archive.namelist()

    sdist = next(dist_dir.glob("*.tar.gz"))
    with tarfile.open(sdist) as archive:
        sdist_templates = {
            Path(name).name
            for name in archive.getnames()
            if "/src/cast/quickstart_templates/" in name and Path(name).name in QUICKSTART_TEMPLATE_FILES
        }
    assert sdist_templates == QUICKSTART_TEMPLATE_FILES


def test_quickstart_generates_project_files_from_packaged_templates(tmp_path, monkeypatch):
    monkeypatch.setattr(quickstart.secrets, "token_urlsafe", lambda length: f"secret-{length}")

    project_dir = generate_quickstart_project(tmp_path)

    settings_content = (project_dir / "mysite" / "settings.py").read_text()
    assert 'SECRET_KEY = "secret-50"' in settings_content
    assert 'ROOT_URLCONF = "mysite.urls"' in settings_content
    assert 'WSGI_APPLICATION = "mysite.wsgi.application"' in settings_content
    assert 'WAGTAIL_SITE_NAME = "mysite"' in settings_content
    assert 'WAGTAILADMIN_BASE_URL = "http://localhost:8000"' in settings_content
    assert 'CAST_MEDIA_UPLOAD_LOCK_DIR = str(BASE_DIR / "upload-locks")' in settings_content
    # Settings of themes are appended to the file.
    assert settings_content.endswith("}\n")
    assert '"transaction_mode": "IMMEDIATE"' in settings_content
    assert '"timeout": 20' in settings_content
    assert '"PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA journal_size_limit=67108864"' in settings_content
    assert "from cast import CAST_APPS, CAST_MIDDLEWARE" in settings_content

    urls_content = (project_dir / "mysite" / "urls.py").read_text()
    assert 'path("cast/", include("cast.urls", namespace="cast"))' in urls_content
    assert 'path("", include(wagtail_urls))' in urls_content

    wsgi_content = (project_dir / "mysite" / "wsgi.py").read_text()
    assert 'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")' in wsgi_content

    manage_py = project_dir / "manage.py"
    manage_content = manage_py.read_text()
    assert manage_content.startswith("#!/usr/bin/env python")
    assert 'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")' in manage_content
    assert manage_py.stat().st_mode & stat.S_IXUSR

    base_template = (project_dir / "mysite" / "templates" / "base.html").read_text()
    assert (
        "<title>{% block title %}{% firstof page.seo_title page.title %}{% endblock %} - mysite</title>"
        in base_template
    )
    assert '<a class="navbar-brand" href="/">mysite</a>' in base_template


@pytest.mark.parametrize("project_name", ["mysite", "café"])
def test_generated_quickstart_project_passes_django_check(tmp_path, monkeypatch, project_name):
    monkeypatch.setattr(quickstart.secrets, "token_urlsafe", lambda length: f"secret-{length}")
    project_dir = generate_quickstart_project(tmp_path, project_name)
    repo_src = Path(__file__).resolve().parents[1] / "src"
    existing_pythonpath = os.environ.get("PYTHONPATH")
    pythonpath_parts = [str(repo_src)]
    if existing_pythonpath:
        pythonpath_parts.append(existing_pythonpath)
    subprocess_env = {**os.environ, "PYTHONPATH": os.pathsep.join(pythonpath_parts)}
    subprocess_env.pop("DJANGO_SETTINGS_MODULE", None)

    result = subprocess.run(
        [sys.executable, "manage.py", "check"],
        cwd=project_dir,
        env=subprocess_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr + result.stdout


def test_quickstart_writes_utf8_in_ascii_locale(tmp_path):
    script = r"""
import codecs
import locale
import sys
from pathlib import Path
from unittest.mock import Mock, patch

from cast import quickstart

# Keep Unicode filesystem paths usable while testing ASCII text I/O defaults.
locale.setlocale(locale.LC_CTYPE, "C")
assert codecs.lookup(locale.getpreferredencoding(False)).name == "ascii"
project_name = "caf\u00e9"
sys.argv = ["django-cast-quickstart", project_name, "--no-superuser"]
with patch.multiple(quickstart, run_migrations=Mock(), collect_static_files=Mock(), run_development_server=Mock()):
    with patch.object(quickstart.subprocess, "run"):
        quickstart.main()

root = Path(project_name)
package = root / project_name
for path in (root / "manage.py", *(package / name for name in ("__init__.py", "settings.py", "urls.py", "wsgi.py"))):
    compile(path.read_bytes(), str(path), "exec")
assert f'WAGTAIL_SITE_NAME = "{project_name}"' in (package / "settings.py").read_text(encoding="utf-8")
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script],
        cwd=tmp_path,
        # The console is strict ASCII too: messages naming the project must not crash.
        env={**os.environ, "LC_ALL": "C.UTF-8", "PYTHONIOENCODING": "ascii:strict"},
        capture_output=True,
        encoding="ascii",
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "Creating Django-Cast project 'caf\\xe9'..." in result.stdout
    assert "Success! Created Django-Cast project at" in result.stdout


@pytest.mark.parametrize(
    "configured,expected",
    [(None, ":backslashreplace"), ("latin-1", "latin-1:backslashreplace"), ("ascii:strict", "ascii:backslashreplace")],
)
def test_manage_py_environment_escapes_console_output(tmp_path, monkeypatch, configured, expected):
    monkeypatch.setenv("SYNTHETIC_QUICKSTART_MARKER", "kept")
    if configured is None:
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    else:
        monkeypatch.setenv("PYTHONIOENCODING", configured)

    environment = quickstart.manage_py_environment(tmp_path / "mysite")

    assert environment["PYTHONIOENCODING"] == expected
    assert environment["SYNTHETIC_QUICKSTART_MARKER"] == "kept"
    assert os.environ.get("PYTHONIOENCODING") == configured


def test_manage_py_environment_lets_children_print_unicode_on_ascii_console(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "ascii:strict")
    child = [sys.executable, "-X", "utf8=0", "-c", "print('static files copied to caf\\u00e9')"]
    strict = subprocess.run(child, capture_output=True, encoding="ascii", errors="replace", timeout=60, check=False)
    escaped = subprocess.run(
        child,
        env=quickstart.manage_py_environment(tmp_path / "mysite"),
        capture_output=True,
        encoding="ascii",
        timeout=60,
        check=False,
    )

    assert strict.returncode != 0 and "UnicodeEncodeError" in strict.stderr
    assert escaped.returncode == 0, escaped.stderr
    assert escaped.stdout == "static files copied to caf\\xe9\n"


def test_escape_unencodable_console_output_only_reconfigures_text_wrappers(monkeypatch):
    plain = io.StringIO()
    wrapped = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
    monkeypatch.setattr(sys, "stdout", plain)
    monkeypatch.setattr(sys, "stderr", wrapped)

    with quickstart.escape_unencodable_console_output():
        print("caf\u00e9", file=sys.stderr)
        assert wrapped.errors == "backslashreplace"

    assert wrapped.errors == "strict"
    assert wrapped.buffer.getvalue() == b"caf\\xe9\n"
    assert plain.getvalue() == ""


@pytest.mark.parametrize(
    "helper,kwargs,interactive",
    [
        (quickstart.run_migrations, {}, False),
        (quickstart.collect_static_files, {}, False),
        (quickstart.create_superuser, {"auto_create": True}, False),
        (quickstart.create_superuser, {"auto_create": False}, True),
    ],
)
def test_manage_py_children_select_generated_project(tmp_path, monkeypatch, helper, kwargs, interactive):
    project = tmp_path / "generated_site"
    foreign_path = str(tmp_path / "foreign_site")
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "foreign_site.settings")
    monkeypatch.setenv("PYTHONPATH", foreign_path)
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii:strict")
    calls = []
    monkeypatch.setattr(quickstart.subprocess, "run", lambda argv, **options: calls.append(options))

    helper(project, **kwargs)

    (options,) = calls
    environment = options.get("env", os.environ)
    assert environment["DJANGO_SETTINGS_MODULE"] == "generated_site.settings"
    assert "PYTHONPATH" not in environment
    assert "PYTHONSAFEPATH" not in environment
    assert environment["PYTHONIOENCODING"] == ("ascii:strict" if interactive else "ascii:backslashreplace")
    assert options.get("stdin") is None
    assert os.environ["DJANGO_SETTINGS_MODULE"] == "foreign_site.settings"
    assert os.environ["PYTHONPATH"] == foreign_path


@pytest.mark.parametrize(
    "helper,arguments",
    [
        (quickstart.run_migrations, ["migrate"]),
        (quickstart.collect_static_files, ["collectstatic", "--noinput"]),
    ],
)
@pytest.mark.parametrize("fails", [False, True])
def test_management_helpers_use_checked_current_interpreter(tmp_path, monkeypatch, helper, arguments, fails):
    project = tmp_path / "project with spaces"
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if fails and kwargs.get("check"):
            raise subprocess.CalledProcessError(7, argv)
        return subprocess.CompletedProcess(argv, 7 if fails else 0)

    monkeypatch.setattr(quickstart.subprocess, "run", run)
    if fails:
        with pytest.raises(subprocess.CalledProcessError) as error:
            helper(project)
        assert error.value.returncode == 7
    else:
        helper(project)
    assert calls == [
        (
            [sys.executable, str(project / "manage.py"), *arguments],
            {"check": True, "env": quickstart.manage_py_environment(project)},
        )
    ]


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("fails", [False, True])
def test_superuser_modes_dispatch_and_propagate_failure(tmp_path, monkeypatch, capsys, automatic, fails):
    project = tmp_path / "project with spaces"
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if fails and kwargs.get("check"):
            raise subprocess.CalledProcessError(9, argv)
        return subprocess.CompletedProcess(argv, 9 if fails else 0)

    monkeypatch.setattr(quickstart.subprocess, "run", run)
    if fails:
        with pytest.raises(subprocess.CalledProcessError) as error:
            quickstart.create_superuser(project, auto_create=automatic)
        assert error.value.returncode == 9
    else:
        quickstart.create_superuser(project, auto_create=automatic)
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:2] == [sys.executable, str(project / "manage.py")]
    guidance = capsys.readouterr().out
    if not automatic:
        assert kwargs == {"check": True, "env": quickstart.manage_py_environment(project, interactive=True)}
        assert argv[2:] == ["createsuperuser"]
        assert "access the Wagtail admin at /cms/" in guidance
        assert "Username: user" not in guidance
        return
    assert kwargs == {"check": True, "env": quickstart.manage_py_environment(project)}
    assert argv[2:4] == ["shell", "-c"]
    assert len(argv) == 5
    assert "Username: user" in guidance
    assert "Password: password" in guidance
    assert "Email: user@example.com" in guidance
    # Inspect the actual emitted snippet without executing it or creating users.
    tree = ast.parse(argv[4])
    guard = next(node for node in tree.body if isinstance(node, ast.If))
    assert isinstance(guard.test, ast.UnaryOp) and isinstance(guard.test.op, ast.Not)
    exists = guard.test.operand
    assert isinstance(exists, ast.Call) and exists.func.attr == "exists"
    lookup = exists.func.value
    assert lookup.func.attr == "filter"
    assert [(kw.arg, ast.literal_eval(kw.value)) for kw in lookup.keywords] == [("username", "user")]
    creations = [
        node
        for statement in guard.body
        for node in ast.walk(statement)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create_superuser"
    ]
    assert len(creations) == 1
    assert [ast.literal_eval(argument) for argument in creations[0].args] == ["user", "user@example.com", "password"]
    assert not any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create_superuser"
        for statement in guard.orelse
        for node in ast.walk(statement)
    )


@pytest.fixture
def quickstart_main_environment(tmp_path, monkeypatch):
    target = tmp_path / "parent with spaces"
    target.mkdir()
    monkeypatch.chdir(target)
    monkeypatch.setattr(sys, "argv", ["django-cast-quickstart", "synthetic_site"])
    events = []
    project = target / "synthetic_site"

    def migration(path):
        assert path == project
        assert (path / "manage.py").exists()
        assert (path / "synthetic_site" / "settings.py").exists()
        assert Path.cwd() == target
        events.append(("migrate", path))

    def collect(path):
        assert Path.cwd() == target
        events.append(("collect", path))

    def superuser(path, *, auto_create):
        events.append(("superuser", path, auto_create))

    def server(path):
        assert path == project
        assert Path.cwd() == project
        events.append(("server", path))

    monkeypatch.setattr(quickstart, "run_migrations", migration)
    monkeypatch.setattr(quickstart, "collect_static_files", collect)
    monkeypatch.setattr(quickstart, "create_superuser", superuser)
    monkeypatch.setattr(quickstart, "run_development_server", server)
    return target, project, events


@pytest.mark.parametrize(
    "option,automatic", [(None, True), ("--interactive-superuser", False), ("--no-superuser", None)]
)
def test_main_orders_setup_and_server(quickstart_main_environment, monkeypatch, option, automatic):
    target, project, events = quickstart_main_environment
    if option:
        monkeypatch.setattr(sys, "argv", ["django-cast-quickstart", "synthetic_site", option])
    quickstart.main()
    expected = [("migrate", project), ("collect", project)]
    if automatic is not None:
        expected.append(("superuser", project, automatic))
    expected.append(("server", project))
    assert events == expected
    assert Path.cwd() == target
    assert (project / "synthetic_site" / "urls.py").is_file()
    assert project.parent == target


@pytest.mark.parametrize("invalid_arguments", [False, True])
def test_main_restores_console_error_handlers(quickstart_main_environment, monkeypatch, invalid_arguments):
    with (
        io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict") as stdout,
        io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="replace") as stderr,
        monkeypatch.context() as console,
    ):
        console.setattr(sys, "stdout", stdout)
        console.setattr(sys, "stderr", stderr)
        if invalid_arguments:
            console.setattr(sys, "argv", ["django-cast-quickstart"])
            with pytest.raises(SystemExit) as error:
                quickstart.main()
            assert error.value.code == 2
        else:
            quickstart.main()

        assert sys.stdout is stdout and stdout.errors == "strict"
        assert sys.stderr is stderr and stderr.errors == "replace"


@pytest.mark.parametrize("failure", ["run_migrations", "collect_static_files", "create_superuser"])
def test_main_cleans_only_owned_project_on_setup_failure(quickstart_main_environment, monkeypatch, failure):
    target, project, events = quickstart_main_environment
    sentinel = target / "keep.txt"
    sentinel.write_text("synthetic sentinel")

    def fail(*args, **kwargs):
        events.append(("failed", failure))
        raise subprocess.CalledProcessError(7, ["synthetic-setup"])

    monkeypatch.setattr(quickstart, failure, fail)
    with pytest.raises(SystemExit) as error:
        quickstart.main()
    assert error.value.code == 1
    expected = [("migrate", project), ("collect", project)][
        : ["run_migrations", "collect_static_files", "create_superuser"].index(failure)
    ]
    assert events == [*expected, ("failed", failure)]
    assert not project.exists()
    assert sentinel.read_text() == "synthetic sentinel"
    assert Path.cwd() == target


@pytest.mark.parametrize("refusal", ["exists", "conflicting-options", "invalid-name"])
def test_main_refuses_before_setup(quickstart_main_environment, monkeypatch, refusal):
    target, project, events = quickstart_main_environment
    if refusal == "exists":
        project.mkdir()
        (project / "keep.txt").write_text("synthetic sentinel")
    elif refusal == "conflicting-options":
        monkeypatch.setattr(
            sys, "argv", ["django-cast-quickstart", "synthetic_site", "--interactive-superuser", "--no-superuser"]
        )
    else:
        monkeypatch.setattr(sys, "argv", ["django-cast-quickstart", "invalid-name"])
    with pytest.raises(SystemExit) as error:
        quickstart.main()
    assert error.value.code == (2 if refusal == "conflicting-options" else 1)
    assert events == []
    assert Path.cwd() == target
    if refusal == "exists":
        assert (project / "keep.txt").read_text() == "synthetic sentinel"
    else:
        assert list(target.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        "class",
        "None",
        "django",
        "cast",
        "wagtail",
        "rest_framework",
        "email",
        "logging",
        "json",
        "site",
        "ｓynthetic_site",
    ],
)
def test_main_rejects_unimportable_names_without_writes(quickstart_main_environment, monkeypatch, name):
    target, _, events = quickstart_main_environment
    monkeypatch.setattr(sys, "argv", ["django-cast-quickstart", name])
    writes = []
    original_mkdir = Path.mkdir

    def record_mkdir(path, *args, **kwargs):
        writes.append(path)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", record_mkdir)
    with pytest.raises(SystemExit) as error:
        quickstart.main()
    assert error.value.code == 1
    assert events == []
    assert list(target.iterdir()) == []
    assert writes == []


def test_main_competing_creator_keeps_its_root(quickstart_main_environment, monkeypatch):
    _, project, events = quickstart_main_environment
    original_mkdir = Path.mkdir

    def competing_mkdir(path, *args, **kwargs):
        if path == project:
            original_mkdir(path)
            (path / "winner").write_text("other creator")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)
    with pytest.raises(SystemExit):
        quickstart.main()
    assert (project / "winner").read_text() == "other creator"
    assert events == []
    assert sorted(p.name for p in project.iterdir()) == ["winner"]


@pytest.mark.parametrize("replacement", ["directory", "symlink", "missing"])
def test_main_cleanup_preserves_replaced_root(quickstart_main_environment, monkeypatch, replacement):
    target, project, _ = quickstart_main_environment
    original = target / "original"

    def replace_and_fail(path):
        path.rename(original)
        if replacement == "directory":
            path.mkdir()
            (path / "winner").write_text("other creator")
        elif replacement == "symlink":
            path.symlink_to(original, target_is_directory=True)
        raise RuntimeError("setup failed")

    monkeypatch.setattr(quickstart, "run_migrations", replace_and_fail)
    with pytest.raises(SystemExit):
        quickstart.main()
    assert (original / "manage.py").exists()
    if replacement == "directory":
        assert (project / "winner").read_text() == "other creator"
    elif replacement == "symlink":
        assert project.is_symlink()
    else:
        assert not project.exists()


@pytest.mark.parametrize("failure", ["spawn", "exit", "chdir", "interrupt"])
def test_main_preserves_completed_project_on_launch_failure(quickstart_main_environment, monkeypatch, capsys, failure):
    target, project, _ = quickstart_main_environment

    def initialized(path):
        (path / "db.sqlite3").write_bytes(b"synthetic database")

    def server(path):
        if failure == "interrupt":
            raise KeyboardInterrupt
        if failure == "spawn":
            raise OSError("spawn failed")
        raise subprocess.CalledProcessError(7, ["runserver"])

    def fail(*args, **kwargs):
        raise OSError("launch failed")

    monkeypatch.setattr(quickstart, "run_migrations", initialized)
    monkeypatch.setattr(quickstart, "run_development_server", server)
    if failure == "chdir":
        real_chdir = os.chdir
        monkeypatch.setattr(quickstart.os, "chdir", lambda path: fail() if path == project else real_chdir(path))
    if failure == "interrupt":
        quickstart.main()
    else:
        with pytest.raises(SystemExit) as error:
            quickstart.main()
        assert error.value.code == 1
        # The same command fails again as long as another program uses the port.
        assert "add a free port to that command" in capsys.readouterr().out
    assert (project / "db.sqlite3").read_bytes() == b"synthetic database"
    assert Path.cwd() == target


def test_two_creators_reserve_root_exclusively(quickstart_main_environment, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    target, project, _ = quickstart_main_environment
    barrier = threading.Barrier(2)
    original_mkdir = Path.mkdir

    def competing_mkdir(path, *args, **kwargs):
        if path == project:
            barrier.wait(timeout=10)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)

    def create():
        try:
            quickstart.main()
        except SystemExit as error:
            return error.code
        return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == [0, 1]
    assert (project / "manage.py").is_file()
    assert Path.cwd() == target


@pytest.mark.parametrize("alias", ["live", "dangling"])
def test_main_refuses_existing_symlink(quickstart_main_environment, alias):
    target, project, events = quickstart_main_environment
    destination = target / "destination"
    if alias == "live":
        destination.mkdir()
    project.symlink_to(destination, target_is_directory=True)
    with pytest.raises(SystemExit):
        quickstart.main()
    assert project.is_symlink()
    assert events == []


@pytest.mark.parametrize("replacement", ["none", "directory", "cleanup-error"])
def test_main_settles_interrupted_initialization(quickstart_main_environment, monkeypatch, capsys, replacement):
    target, project, _ = quickstart_main_environment
    migrate = quickstart.run_migrations

    def interrupt(path):
        (path / "db.sqlite3").write_bytes(b"synthetic database")
        if replacement == "directory":
            path.rename(target / "original")
            path.mkdir()
            (path / "winner").write_text("other creator")
        raise KeyboardInterrupt

    def deny_cleanup(path):
        raise PermissionError("cleanup denied")

    monkeypatch.setattr(quickstart, "run_migrations", interrupt)
    with monkeypatch.context() as cleanup:
        if replacement == "cleanup-error":
            cleanup.setattr(quickstart.shutil, "rmtree", deny_cleanup)
        with pytest.raises((SystemExit, KeyboardInterrupt)) as error:
            quickstart.main()
    assert isinstance(error.value, SystemExit)
    assert error.value.code == 130
    guidance = capsys.readouterr().out
    assert "Initialization interrupted" in guidance
    if replacement == "directory":
        assert (project / "winner").read_text() == "other creator"
    elif replacement == "cleanup-error":
        assert (project / "db.sqlite3").exists()
        assert str(project) in guidance
        assert "cleanup denied" in guidance
    else:
        assert not project.exists()
        monkeypatch.setattr(quickstart, "run_migrations", migrate)
        quickstart.main()
        assert (project / "manage.py").is_file()


@pytest.mark.parametrize("outcome", ["ready", "legacy-banner", "bind-failure", "exited", "timeout", "interrupt"])
def test_main_opens_browser_only_for_live_child_readiness(tmp_path, monkeypatch, capsys, outcome):
    project = tmp_path / "synthetic_site"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["django-cast-quickstart", "synthetic_site", "--no-superuser"])
    monkeypatch.setattr(quickstart, "run_migrations", lambda path: None)
    monkeypatch.setattr(quickstart, "collect_static_files", lambda path: None)
    opened = []
    clock = iter([100, 131 if outcome == "timeout" else 106])
    monkeypatch.setattr(quickstart, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock))}))

    class InlineThread:
        def __init__(self, *, target, daemon):
            assert daemon
            self.target = target

        def start(self):
            self.target()

    class Server:
        returncode = None

        def __init__(self, argv, **kwargs):
            assert argv == [sys.executable, "-u", str(project / "manage.py"), "runserver", "--noreload"]
            assert kwargs["env"]["DJANGO_SETTINGS_MODULE"] == "synthetic_site.settings"
            self.stdout = self.output()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def output(self):
            yield "Performing system checks...\n"
            assert not opened
            if outcome == "bind-failure":
                yield "Error: That port is already in use.\n"
            elif outcome == "interrupt":
                raise KeyboardInterrupt
            else:
                kind = "" if outcome == "legacy-banner" else "WSGI "
                banner = f"Starting {kind}development server at http://127.0.0.1:8000/\n"
                yield banner
                yield banner

        def poll(self):
            return 0 if outcome == "exited" else self.returncode

        def wait(self):
            self.returncode = 1 if outcome == "bind-failure" else 0
            return self.returncode

        def terminate(self):
            opened.append("terminated")

    monkeypatch.setattr(quickstart.threading, "Thread", InlineThread)
    monkeypatch.setattr(quickstart.subprocess, "Popen", Server)
    monkeypatch.setattr(quickstart.webbrowser, "open", opened.append)

    if outcome == "bind-failure":
        with pytest.raises(SystemExit) as error:
            quickstart.main()
        assert error.value.code == 1
        assert "already in use" in capsys.readouterr().out
    else:
        quickstart.main()
    if outcome in {"ready", "legacy-banner"}:
        assert opened == ["http://127.0.0.1:8000/cms/"]
    elif outcome == "interrupt":
        assert opened == ["terminated"]
        assert "Development server stopped" in capsys.readouterr().out
    else:
        assert opened == []
