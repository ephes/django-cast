############
Installation
############

Django Cast can be installed as a standalone project or integrated into an existing Django application.

*****************
Choose a Workflow
*****************

django-cast has several setup and demonstration tools for different audiences:

**Start a new developer project**
  Use ``django-cast-quickstart``. It generates a Django project and starts a
  development server, so it still assumes Python, ``uv`` or ``pip``, and a
  terminal. It is not a production deployment tool.

**Add django-cast to an existing Django project**
  Follow :ref:`the integration instructions <integrating-into-existing-projects>`
  below and configure the package explicitly in the host project.

**Work on django-cast itself**
  Use ``example/scripts/bootstrap_example_data.py`` to create disposable blog
  and podcast content for the repository's example project. See
  :doc:`development` for the contributor workflow.

**Develop or test a theme**
  Run the ``ensure_reference_site`` management command in a configured Django
  project. It creates repeatable content that exercises django-cast's theme
  templates; see :doc:`reference/management-commands`.

An experimental sibling product, Cast Studio, is exploring a packaged desktop
application for non-developers. It is separate from django-cast and is not a
currently available installation path. Cast Studio-specific desktop lifecycle,
authentication, backup, and onboarding behavior do not belong in the
``django-cast-quickstart`` workflow.

**************
Prerequisites
**************

Before you begin, ensure you have:

- Python 3.11.5 or higher
- Django 5.2.20+ on the 5.2 line, 6.0.11+ on 6.0, or 6.1.4+ on 6.1
- Wagtail 7.0.9+ on the 7.0 LTS branch, 7.4.5+ on the 7.4 LTS branch,
  8.0.2+ on 8.0, or 8.1.1+ on 8.x (the unpatched 7.1 and 7.2 branches and the end-of-life 7.3 branch
  are excluded)
- SQLite 3.51.3 or newer in that Python for a quickstart project
  (``python -c "import sqlite3; print(sqlite3.sqlite_version)"``), because it uses WAL
  mode; see :doc:`operations/deployment`
- `uv <https://docs.astral.sh/uv/>`_ (recommended) or pip
- `ffmpeg <https://ffmpeg.org/download.html>`_ with ``ffprobe``, if you want to upload audio:
  django-cast reads the duration of every audio file with it and refuses the upload
  without it. Videos work without ffmpeg, but get no poster image

Wagtail 7.3 is no longer supported starting with django-cast 0.2.66. Its upstream
security support ended on 25 August 2026, and its modelsearch dependency range
conflicts with django-cast's new minimum of 1.3.2. Sites on 7.3 should upgrade to
Wagtail 7.4.5 or newer on the 7.4 LTS branch before updating django-cast. Follow
the `Wagtail upgrade guide <https://docs.wagtail.org/en/stable/releases/upgrading.html>`_,
including migrations and static asset collection. Wagtail 7.0 LTS support is
unchanged; the minimum Python and Django versions are unchanged.

******************
New Project Setup
******************

The fastest way for a developer to start a new django-cast project is the
``django-cast-quickstart`` command:

.. code-block:: shell

    # Create a new directory for your project
    mkdir myproject
    cd myproject

    # Create virtual environment and install django-cast
    uv venv
    uv pip install django-cast

    # Create a new django-cast project
    uv run django-cast-quickstart mysite

Choose a Python identifier that is not a keyword (for example, ``class``) or
one of the reserved package names ``django``, ``cast``, ``wagtail`` and
``rest_framework``, and that does not shadow an importable module such as
``email``, ``json``, ``logging`` or ``site`` (the generated project
root comes first on ``sys.path``). These names are refused before files or
child commands are created. The project directory is reserved exclusively: an existing directory,
file or symlink is never reused. Setup failure removes only the root created by
that invocation, provided its filesystem identity has not changed. Ctrl+C
during initialization uses the same cleanup and exits with status 130. If
cleanup fails, quickstart reports the path and filesystem error so you can
inspect the directory before retrying.

Once migrations, static collection and optional superuser creation succeed,
the project is retained even if changing directory, opening the browser or
starting the server fails. Quickstart launches the server without the
autoreloader and opens the CMS at ``http://127.0.0.1:8000/cms/`` if that child reports a successful
bind within 30 seconds and is still running. A nonzero server exit returns failure; Ctrl+C stops
the server normally. The command restores its original working directory.
Quickstart always uses port 8000. If another program uses it, the project is
complete, but the server does not start: run ``cd mysite`` and then
``uv run python manage.py runserver 8001``, and use 8001 instead of 8000 in the addresses below.
Retry a completed project with ``cd mysite`` then
``uv run python manage.py runserver``; rerunning quickstart refuses that directory.
Do not use the generated default credentials for a public deployment.

This command will:

1. Create a complete Django project structure
2. Configure all required settings
3. Run database migrations
4. Collect static files (including JavaScript for galleries and audio players)
5. Create a superuser account (username: ``user``, password: ``password``)
6. Start the development server
7. Open your browser to the Wagtail admin interface

The package metadata excludes the vulnerable dependency releases identified by
the project's security audit. Refresh the resolved dependencies in an existing
environment when upgrading django-cast, then audit that application-specific
resolution rather than assuming package metadata covers future advisories.
Each supported Django line requires the patches from the
`December 2026 Django security releases <https://www.djangoproject.com/weblog/2026/dec/02/security-releases/>`_.
``just audit-floors`` and ``just audit-dependencies`` audit each minimum separately as
well as the resolved runtime dependencies.
These checks use current advisory data, so a previously passing minimum can
require a policy update without an application-code regression.

Security floors for Wagtail's HTTP, HTML parsing, and image-decoding dependency
stack are published in django-cast's metadata deliberately: this makes an
upgrade replace vulnerable versions retained in an otherwise compatible
application lock. The oldest supported Wagtail branch is tested with these
floors. urllib3 requires 2.8.1 or later for its streaming and proxy advisories and
sqlparse 0.6.1 or later. Pillow requires 13.0.0 or later and
Django REST Framework 3.18.2 or later for the advisories reported against their
previous minima. Applications should review any conflicting pins rather than bypass the
security constraints.

.. warning::
   The default credentials (``user``/``password``) are for development only.
   Always change them before deploying to production!

Command Options
===============

The quickstart command supports several options:

.. code-block:: shell

    # Default: Creates superuser with user/password
    uv run django-cast-quickstart mysite

    # Prompt for custom superuser credentials
    uv run django-cast-quickstart mysite --interactive-superuser

    # Skip superuser creation
    uv run django-cast-quickstart mysite --no-superuser

The project name must be an NFKC-normalized Python identifier, such as ``mysite``
or ``café``. Python keywords, reserved package names and names that shadow
existing modules are refused. Quickstart reads its templates and writes the
generated Python and HTML files as UTF-8 regardless of the locale's text encoding.
Console messages from quickstart and its non-interactive ``manage.py`` steps
(``migrate``, ``collectstatic``, default superuser creation and ``runserver``)
escape characters the terminal encoding cannot show instead of failing. When
called in an existing Python process, quickstart restores the original stdout
and stderr error handlers when it exits.

Quickstart's ``manage.py`` steps explicitly use the generated settings and
import from the generated project and the active Python installation.
Caller overrides through ``DJANGO_SETTINGS_MODULE`` and ``PYTHONPATH`` do not
apply. Interactive superuser creation reads from the terminal with strict
encoding error handling.

The interactive and no-superuser options cannot be combined. An existing project
directory is refused before setup begins. If setup fails after quickstart creates
the project, its generated directory is removed; unrelated sibling files remain.
Setup runs migrations, collects static files and optionally creates a superuser
before changing into the new project and starting its development server.

After Quickstart
================

Once the server is running, you can:

1. **Access the Wagtail admin** at ``http://localhost:8000/cms/``
2. **Access the Django admin** at ``http://localhost:8000/admin/``
3. **View your site** at ``http://localhost:8000/``. It shows Wagtail's welcome page
   until you add your own pages.

The :doc:`tutorial` continues here with your first blog and podcast.

.. _integrating-into-existing-projects:

***********************************
Integrating Into Existing Projects
***********************************

This section explains how to add django-cast to an existing Django project.

.. note::
   If you're starting a new project, use the quickstart method above instead,
   which automates most of these steps.

Installation
============

Install django-cast in your virtual environment:

.. code-block:: shell

    pip install django-cast
    # or with uv
    uv pip install django-cast

Configure Django
================

Settings
--------

Add the required apps and middleware to your Django settings:

.. code-block:: python

   # settings.py
   from cast import CAST_APPS, CAST_MIDDLEWARE

   INSTALLED_APPS = [
       # Your existing Django apps...
       "django.contrib.admin",
       "django.contrib.auth",
       "django.contrib.contenttypes",
       "django.contrib.sessions",
       "django.contrib.messages",
       "django.contrib.staticfiles",
       "django.contrib.sites",  # Required by django-cast
   ] + CAST_APPS  # Adds all django-cast required apps

   MIDDLEWARE = [
       # Your existing middleware...
       "django.middleware.security.SecurityMiddleware",
       "django.contrib.sessions.middleware.SessionMiddleware",
       "django.middleware.common.CommonMiddleware",
       "django.middleware.csrf.CsrfViewMiddleware",
       "django.contrib.auth.middleware.AuthenticationMiddleware",
       "django.contrib.messages.middleware.MessageMiddleware",
       "django.middleware.clickjacking.XFrameOptionsMiddleware",
   ] + CAST_MIDDLEWARE  # Adds Wagtail and other required middleware

.. note::
   ``CAST_APPS`` includes django-cast itself plus its required runtime apps:
   Wagtail, Django REST Framework, django-filter, django-htmx, comments
   support, django-vite, and their dependencies.

   ``CAST_MIDDLEWARE`` includes the django-cast-required request middleware:
   HTMX support and Wagtail's redirect middleware.

Required Settings
-----------------

Add these essential settings:

.. code-block:: python

   # Wagtail settings
   WAGTAIL_SITE_NAME = "My Site"
   WAGTAILADMIN_BASE_URL = "http://localhost:8000"

   # Site ID for django.contrib.sites
   SITE_ID = 1

   # Media files (user uploads)
   MEDIA_ROOT = BASE_DIR / "media"
   MEDIA_URL = "/media/"

   # Static files: collectstatic copies them here
   STATIC_ROOT = BASE_DIR / "staticfiles"

   # The JavaScript of django-cast, built with Vite
   DJANGO_VITE = {
       "cast": {"static_url_prefix": "cast/vite/"},
   }

   # Allows the next audio or video upload as soon as one is done
   CAST_MEDIA_UPLOAD_LOCK_DIR = str(BASE_DIR / "upload-locks")

If your project already sets ``STATIC_ROOT``, keep your value. If it already uses
django-vite, add the ``"cast"`` entry to your ``DJANGO_VITE``. Without ``STATIC_ROOT``
no ``manage.py`` command starts, and without the ``"cast"`` entry the pages of a blog
answer with an error 500.

Without :ref:`CAST_MEDIA_UPLOAD_LOCK_DIR <cast_media_upload_lock_dir>`, a user who has
uploaded an audio or video file has to wait two hours before the next one. The directory is
for a site on one host and has to survive a new release. If several hosts take uploads,
leave it out and shorten :ref:`CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS
<cast_editor_media_upload_lock_seconds>` instead.

Leave ``WAGTAILIMAGES_IMAGE_MODEL`` unset for a standard installation. django-cast
uses Wagtail's built-in ``wagtailimages.Image`` and its rendition model; it does
not provide a ``cast.Image`` model.

Optional Settings
-----------------

Configure additional features as needed:

.. code-block:: python

   # Image renditions
   CAST_IMAGE_FORMATS = ["jpeg", "avif"]  # Modern image formats

   # Responsive image slots
   CAST_REGULAR_IMAGE_SLOT_DIMENSIONS = [
       (1110, 740),
   ]

   # Comments
   CAST_COMMENTS_ENABLED = True
   COMMENTS_APP = "cast.comments"
   CAST_COMMENTS_EXCLUDE_FIELDS = ("email", "url", "title")

Each tuple defines a layout slot. django-cast generates multiple responsive
renditions per slot for different pixel densities and serves them through
``srcset``.

django-cast ships German translations. A site whose ``LANGUAGE_CODE`` is
German (``de``, ``de-DE``, …) or that activates German per request, for example
with ``LocaleMiddleware``, shows the texts of the bundled themes in German;
Wagtail admin users who chose German see German labels where the catalog has
them. To change a wording, put your own catalog in ``LOCALE_PATHS``; it takes
precedence over the catalogs of installed apps.

django-cast does not require a custom authentication backend by default.
If your project already uses django-allauth or other authentication packages,
keep your existing auth settings; django-cast integrates with Django's normal
user model and Wagtail admin permissions.

URL Configuration
=================

Update your main URL configuration:

.. code-block:: python

   # urls.py
   from django.contrib import admin
   from django.urls import include, path
   from django.conf import settings
   from django.conf.urls.static import static
   from cast import cast_and_wagtail_urls

   urlpatterns = [
       path("admin/", admin.site.urls),
       path("", include(cast_and_wagtail_urls)),  # Includes all Cast and Wagtail URLs
   ]

   if settings.DEBUG:
       urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

Database Setup
==============

Create and run migrations:

.. code-block:: shell

   python manage.py migrate
   python manage.py createsuperuser

Until you have collected the static files in the next step, Django warns that it cannot
read the Vite manifest file (``django_vite.W001``). You can ignore that here.

Static Files
============

django-cast includes JavaScript for galleries and audio players. Collect static files,
also for local development and again after every upgrade of django-cast:

.. code-block:: shell

   python manage.py collectstatic

Create Initial Content
======================

1. Start the development server:

   .. code-block:: shell

      python manage.py runserver

2. Log into the Wagtail admin at http://localhost:8000/cms/
3. Follow the :doc:`tutorial`, which creates a blog below the start page of your site.

If your project had no Wagtail pages before, the start page is Wagtail's
**Welcome to your new Wagtail site!**. Do not delete it: Wagtail would delete the site
with it, and no page would have an address any more. :ref:`replace_welcome_page` shows how
to use a page of your own instead.

Advanced Integration
====================

Custom Templates
----------------

Override Cast templates by creating your own in your project's template directory:

.. code-block:: text

   templates/
   └── cast/
       ├── blog_list_page.html
       ├── post.html
       └── ...

Custom Settings Module
----------------------

For complex projects, create a separate settings module:

.. code-block:: python

   # settings/cast.py
   # All django-cast specific settings
   CAST_IMAGE_FORMATS = ["jpeg", "avif"]
   # ... other Cast settings

   # settings/__init__.py
   from .base import *
   from .cast import *

Testing the Integration
-----------------------

Verify your installation:

.. code-block:: python

   # Check if models are available
   python manage.py shell
   >>> from cast.models import Blog, Post
   >>> Blog.objects.all()

*************************
Next Steps
*************************

Your First Blog and Podcast
===========================

The :doc:`tutorial` creates a blog, a post, a podcast and an episode step by step.

Further Configuration
=====================

- Customize templates in ``templates/cast/``
- Configure additional settings (see :doc:`reference/settings`)
- Set up a production database, PostgreSQL or SQLite (see :doc:`operations/deployment`)
- Configure media file storage for production (see :doc:`media/overview`)
- Deploy to your hosting provider (see :doc:`operations/deployment`)
