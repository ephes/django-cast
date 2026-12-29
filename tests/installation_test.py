import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

from django.urls import resolve

REPO_ROOT = Path(__file__).resolve().parents[1]

# What ``django-admin startproject`` writes and the manual does not replace. Nothing that
# django-cast needs may be added here: it belongs into the manual.
STARTPROJECT_SETTINGS = """\
from pathlib import Path
BASE_DIR = Path(__file__).resolve().parent
SECRET_KEY = "synthetic-installation-test"
DEBUG = True
ALLOWED_HOSTS = []
ROOT_URLCONF = "installation_urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"}}
STATIC_URL = "static/"
"""

CHECK_INSTALLATION = """\
import re

import django
django.setup()
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import Client
from wagtail.documents import get_document_model
from wagtail.images import get_image_model
from wagtail.models import Page

image = get_image_model()
assert apps.get_model(image._meta.label) is image
assert image._meta.label == "wagtailimages.Image"
rendition = image.get_rendition_model()
assert apps.get_model(rendition._meta.label) is rendition
assert rendition._meta.get_field("image").remote_field.model is image

call_command("check", databases=["default"], fail_level="WARNING")

from cast.media_ingest import upload_lock
from cast.models import Blog, HomePage, Post

user = get_user_model().objects.create_superuser("user", "user@example.com", "password")
body = [{"type": "overview", "value": [{"type": "paragraph", "value": "<p>Hello</p>"}]}]
# As in the tutorial: below the start page that Wagtail created.
welcome = Page.objects.get(title="Welcome to your new Wagtail site!")
blog = welcome.add_child(instance=Blog(title="My Tech Blog", slug="my-tech-blog", owner=user))
blog.add_child(instance=Post(title="First Post", slug="first-post", owner=user, body=body))
welcome.add_child(instance=HomePage(title="Start", slug="start", owner=user, body=body[0]["value"]))
get_document_model().objects.create(title="A document", file=ContentFile(b"text", name="a.txt"))

client = Client(headers={"host": "localhost"})
client.force_login(user)
for path, title in (
    ("/my-tech-blog/", "My Tech Blog"),
    ("/my-tech-blog/first-post/", "First Post"),
    ("/start/", "Start"),
    ("/cms/documents/", None),
):
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code)
    if title is not None:
        assert re.findall(r"<title>(.*?)</title>", response.text) == [title], path

# The next upload does not have to wait until a cache entry expires.
for _ in range(2):
    with upload_lock(user):
        pass
"""


def documented_code(manual: str, heading: str) -> str:
    """Return the first Python block below a heading of the manual."""
    section = manual.split(f"\n{heading}\n", 1)[1]
    code = re.search(r"\.\. code-block:: python\n\n((?:[ \t]+[^\n]*\n|\n)+)", section)
    assert code is not None
    return textwrap.dedent(code[1])


def test_manual_installation_runs_a_blog(tmp_path):
    """Execute the manual as written, independently of tests.settings and the quickstart."""
    manual = (REPO_ROOT / "docs" / "installation.rst").read_text()
    settings = [
        documented_code(manual, heading)
        for heading in (
            "Settings\n--------",
            "Required Settings\n-----------------",
            "Optional Settings\n-----------------",
        )
    ]
    (tmp_path / "installation_settings.py").write_text("\n".join([STARTPROJECT_SETTINGS, *settings]))
    (tmp_path / "installation_urls.py").write_text(documented_code(manual, "URL Configuration\n================="))
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "installation_settings",
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(REPO_ROOT / "src")]),
    }
    # The commands of the manual, each in its own process.
    for arguments in (
        ["-m", "django", "migrate", "--verbosity=0"],
        ["-m", "django", "collectstatic", "--noinput", "--verbosity=0"],
        ["-c", CHECK_INSTALLATION],
    ):
        result = subprocess.run(
            [sys.executable, *arguments],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr + result.stdout


def test_tutorial_names_existing_feed_addresses():
    """The addresses of the tutorial exist below the ``cast/`` prefix of the manual and the quickstart."""
    tutorial = (REPO_ROOT / "docs" / "tutorial.rst").read_text()
    addresses = re.findall(r"``(/[^`]*/feed/[^`]*)``", tutorial)
    assert len(addresses) == 5
    for address in addresses:
        assert address.startswith("/cast/"), address
        match = resolve("/" + address.removeprefix("/cast/"), urlconf="cast.urls")
        assert match.kwargs["slug"] == "my-podcast"
