===========
Development
===========

This guide covers everything you need to know to contribute to django-cast development.

Planning Future Work
====================

Planned work is tracked in the
`project backlog <https://github.com/ephes/django-cast/blob/develop/BACKLOG.md>`_.
Add or update backlog entries there instead of maintaining separate planned-work
lists in the README or docs.

Development Environment Setup
=============================

Prerequisites
-------------

Before you begin, ensure you have the following installed:

- Python 3.11.5 or higher
- Node.js 20.19 or higher (or Node.js 22.12 or higher)
- `uv <https://github.com/astral-sh/uv>`_ for Python package management
- `just <https://github.com/casey/just>`_ command runner
- Git

Cloning the Repository
----------------------

Start by forking and cloning the django-cast repository:

.. code-block:: bash

   $ git clone git@github.com:your-username/django-cast.git
   $ cd django-cast
   $ git checkout develop

.. note::

   Development happens on the ``develop`` branch. The ``main`` branch is reserved for stable releases.

Setting Up the Python Environment
---------------------------------

Create a virtual environment and install all dependencies:

.. code-block:: bash

   $ just install
   # or directly: uv sync

The install command will:

- Create a virtual environment if one doesn't exist
- Install django-cast in editable mode
- Install all development dependencies, including the shared ``test`` dependency group

The repository intentionally does not track ``uv.lock`` because its test matrix
resolves several supported Django and Wagtail branches. After ``uv sync``, audit
the frozen local runtime resolution, including optional extras, with:

.. code-block:: console

   $ just audit-dependencies

Setting Up the JavaScript Environment
-------------------------------------

Navigate to the JavaScript directory and install dependencies:

.. code-block:: bash

   $ cd javascript
   $ npm ci

Audit the full committed JavaScript lock, including development packages, with:

.. code-block:: console

   $ npm audit --package-lock-only --include=dev

``just check-javascript`` (part of ``just check``) runs this independent audit; the
manual-only GitHub Actions workflow runs it only on dispatch.
Do not expose the Vite/Vitest development servers to untrusted clients: development
tooling is included in the audit even though it is not shipped player code.

Bootstrap5 Theme (Required for Example App)
-------------------------------------------

The example app uses the Bootstrap5 theme, which lives in a sibling repo.
Install it in editable mode:

.. code-block:: bash

   $ uv pip install -e ../cast-bootstrap5

If ``cast-bootstrap5`` is not available, the example app will fall back to the
built-in ``bootstrap4`` theme.

Database Setup
--------------

Create and migrate the development database:

.. code-block:: bash

   $ cd example
   $ uv run python manage.py migrate

Bootstrap demo content (recommended after a clean DB rebuild):

.. code-block:: bash

   $ uv run python scripts/bootstrap_example_data.py --reset-db

Reset is explicit and only works when the configured default database points
to the example project's ``db.sqlite3`` on SQLite. Static collection runs before
demo content is seeded. If collection or database seeding fails, retry without
``--reset-db`` once the database has been migrated.

.. note::

   This repository contains two ``manage.py`` entry points:

   - ``manage.py`` (repository root) defaults to ``tests.settings`` and is mainly used for running the test suite.
   - ``example/manage.py`` uses ``example_site.settings.dev`` and is intended for interactive development.

Running the Development Server
------------------------------

Django-cast is typically developed as an installed package in a separate project.
For quick testing, you can use the example project:

.. code-block:: bash

   $ cd example
   $ uv run python manage.py runserver

Or start Django + both Vite dev servers together:

.. code-block:: bash

   $ just dev

.. note::

   ``just dev`` will skip the Bootstrap5 or cast-vue Vite servers if the sibling
   repos (``../cast-bootstrap5`` or ``../cast-vue``) are missing, and the example
   app will fall back to the built-in ``bootstrap4`` theme.

For agent-friendly local workflow, you can also use:

.. code-block:: bash

   $ just dev-tmux          # create detached tmux session "cast-dev" (run again to attach)
   $ just dev-status        # quick health/status output
   $ just dev-logs django   # tail one service log
   $ just dev-logs-dir      # print current log directory
   $ just dev-open          # open http://localhost:8000

For JavaScript development with hot reloading:

.. code-block:: bash

   $ cd javascript
   $ npm run dev

For the Bootstrap5 theme assets (default theme), run its Vite dev server too:

.. code-block:: bash

   $ cd ../cast-bootstrap5/javascript
   $ npm run dev

If you have the optional ``cast-vue`` theme installed, run its Vite dev server
as well (see the cast-vue repository for details).

If you do not want to run Vite, set these environment variables to use the
prebuilt manifests instead:

.. code-block:: bash

   $ export CAST_VITE_DEV_MODE=0
   $ export CAST_BOOTSTRAP5_VITE_DEV_MODE=0
   $ export CAST_VUE_VITE_DEV_MODE=0

.. note::

   Podcast pages (Podlove player) rely on the Vite dev server during local
   development. Keep the relevant ``npm run dev`` process running while
   testing podcast list/detail pages to ensure the player loads.

Styleguide
----------

Use two different URLs during frontend verification. They serve different purposes.

.. note::

   These dev-only routes are gated by ``CAST_ENABLE_DEV_TOOLS`` (or deprecated
   ``CAST_ENABLE_STYLEGUIDE`` alias). If disabled, they return ``404``.
   The styleguide route is still available, but the long-term direction is the
   reference-site workflow (``ensure_reference_site`` + real page checks).

Component preview route (log in to the Wagtail admin as a staff user first;
the route seeds pages and media and is limited to staff):

.. code-block:: bash

   http://localhost:8000/cast/styleguide/

This renders seeded preview components for the active theme (cards, media blocks,
comments, galleries, podcast snippets). It is the fastest way to inspect visual
regressions in isolated sections. Installed django-cast packages include the
audio and video fixtures for local styleguide seeding, using a generated
440 Hz tone and a test-pattern video. Callers of
``cast.devdata.create_m4a_file`` and ``create_mp4_file`` can supply a
``fixture_dir`` to use their own files. The styleguide seed account uses the
configured Django user model and its ``USERNAME_FIELD``. The account is
inactive and has an unusable password.

Real list-page behavior route:

.. code-block:: bash

   http://localhost:8000/styleguide-blog/

This is a real Wagtail blog index page. Use it for end-to-end checks of:

- search query behavior (``?search=python``)
- facet selection (``?date_facets=2026-02&tag_facets=django``)
- filter + pagination/navigation interactions

.. note::

   ``/styleguide-blog/`` is created by the styleguide seeder. If it returns a
   404, create/update reference content first:

   .. code-block:: bash

      $ just ensure-reference-site

Switch styleguide theme via query param:

.. code-block:: bash

   http://localhost:8000/cast/styleguide/?theme=bootstrap4

If the requested theme does not provide styleguide templates, the view falls
back to a built-in theme and shows a warning banner.

Theme comparison and screenshots
--------------------------------

Compare themes side-by-side in the browser:

.. code-block:: bash

   http://localhost:8000/cast/theme-compare/?path=/styleguide-blog/

The comparison ``path`` must be a local absolute path (starting with one
``/``); query strings are supported. External/network paths, backslashes,
control characters and leading/trailing whitespace fall back to
``/styleguide-blog/``. The comparison route requires enabled development tools
and returns 404 when they are disabled.

Run the browser URL-boundary regression locally with
``CAST_RUN_BROWSER=1 uv run pytest tests/theme_compare_browser_test.py``
(after ``uv run playwright install chromium``). It resolves the rendered
iframe URLs in Chromium without navigating to the supplied destinations.

Use Playwright helpers for screenshots and console-error checks:

.. code-block:: bash

   $ just screenshot /styleguide-blog/ --theme bootstrap5
   $ just screenshot-all /styleguide-blog/
   $ just check-page /styleguide-blog/ --theme bootstrap5
   $ just compare-page /styleguide-blog/

Each capture owns a fresh context; contexts and browsers close on success and
failure. Cleanup failures are attached as notes to the original error rather
than replacing it. Health responses must contain a list of records with
nonempty string slugs. Unavailable health endpoints use the fallback themes;
malformed records or output names that collide after ASCII normalization
(case-insensitive) stop the run. Screenshots use contained single-component
filenames; metadata retains the original theme label. Theme query values are
URL-encoded and replace any existing ``theme`` parameter, preserving other
query values and the fragment.

Comparison reports render captured paths, labels, URLs and diagnostics as
escaped text, including image descriptions. Captured console/network messages
are safe to inspect as text in the generated report.

``check-page`` requires a final navigation response with a 2xx status, as well
as no console/page errors or failed requests. HTTP 404/500, other non-2xx statuses
and missing responses fail with exit 1; redirects are assessed by their final
response. Navigation exceptions propagate after cleanup. Screenshot metadata
includes ``http_status`` and ``response_url`` (null if no response), preserving
the requested URL separately. Capturing a screenshot itself does not certify a
successful HTTP response. Screenshot-all status lines flag HTTP/diagnostic
failures; comparison cards show the HTTP status and final response URL.

If this is your first Playwright run on a machine, install browser binaries:

.. code-block:: bash

   $ uv run playwright install chromium

The native player Share dialog can be checked in Chromium with
``CAST_RUN_BROWSER=1 uv run pytest tests/native_player_browser_test.py``.
Run ``just js-build-vite`` first so the check exercises the shipped asset.

Asset freshness checks
----------------------

Detect stale built assets compared to source files:

.. code-block:: bash

   $ just verify-assets

Without explicit options the CLI detects known repository layouts. Supplying
either ``--source-dir`` or ``--manifest`` selects explicit mode: supply both
options in equal numbers (repeat them for multiple pairs). Exit codes are 0
for all fresh pairs, 1 for failed verification, and 2 for configuration errors.

JSON manifests must contain valid Vite entries: every file, CSS sidecar and
asset must exist inside the build directory, and imports/dynamic imports must
reference existing entries. Symlinks escaping the build directory are rejected.
For manifests inside ``.vite/``, outputs are relative to its parent directory.
Explicit CSS outputs retain timestamp-only checking. Freshness compares mtimes;
it does not prove content equivalence or detect all configuration changes.

In ``DEBUG`` mode, django-cast also emits system check warning ``cast.W001``
when local Vite source files are newer than the built manifest. Equal mtimes
are considered fresh. Regression fixtures use fixed whole-second mtimes rather
than sleeps or filesystem creation order.

Bundle size reports
-------------------

Run ``just js-bundles --plain --include-static-js`` for a text inventory of
shipped Vite JS and CSS, the separate comments build, and optional additional
static JS. Initial totals include entries and their recursive static imports.
Deferred totals cover dynamic imports and their dependencies that do not
already appear in the initial inventory. The traversal queues shared chunks
once per group and gives initial imports priority. The built JS total includes both
groups and the comments build. An unresolved manifest import makes the
reported totals incomplete. The command prints the referring manifest key,
the unresolved key and its initial or deferred context to standard error,
then exits with status 2.

Rows retain attribution to manifest records, including shared stylesheets.
Each total counts a normalized output path once. Missing files remain visible
as rows and contribute no bytes. Empty files still have a gzip header. Each
report measures raw and fixed-mtime gzip sizes from one open file per normalized
path. It reads up to the original file size plus a one-byte probe and aborts
if the file grows, shrinks, or its modification or change time differs after
reading. After measuring all assets, the command rechecks the shipped manifest
and every measured asset. If any of these files changed or disappeared, it
exits with status 2 before printing any rows or totals. Rerun the report after
the build finishes.
Gzip is a local estimate of transfer size.

Translations
------------

django-cast ships a German catalog in ``src/cast/locale/de/LC_MESSAGES``. Both
``django.po`` and the compiled ``django.mo`` are committed, so installed sites
use the translations without running ``compilemessages``. The catalog
covers the templates, the editor forms and all other Python strings. The few that
visitors of existing German sites know in English stay untranslated on purpose;
``tests/translation_catalog_test.py`` lists them.

After changing translatable strings, regenerate the catalog, translate the new
entries in ``django.po``, and regenerate again to compile ``django.mo``:

.. code-block:: bash

   $ just messages        # update django.po and compile django.mo
   $ just check-messages  # fail if the committed pair is stale

Both recipes need GNU gettext (``msgmerge``, ``xgettext``, ``msgfmt``; for
example ``brew install gettext``). ``scripts/messages.py`` extracts from a copy
of ``src/cast`` only (never ``build/``, ``example/`` or ``tests/``), keeps new
messages untranslated instead of guessing fuzzy matches, drops obsolete ones,
and keeps the ``POT-Creation-Date`` header so an unchanged tree regenerates the
same ``django.po``. ``check-messages`` compares what the catalogs say, not
their bytes (``.po`` files without wrapping and locations, ``.mo`` files as
parsed message tables), so another gettext version that wraps lines
differently does not make the check fail; it still fails when it extracts
different messages. ``just check`` runs ``check-messages``, and
``tests/translation_catalog_test.py`` fails when ``django.mo`` no longer matches
``django.po``. Translations use the informal "du". Never interpolate into a
message before translating it (``_(f"...")``): use a placeholder such as
``_("Invalid line: %(line)s")``. Machine-readable output, such as feed values,
must not use translated choice labels.

Comparing the output of two versions
------------------------------------

A refactoring of the read path should not change what visitors get. To compare the
working tree with a Git revision, byte for byte:

.. code-block:: bash

   $ uv run python scripts/compare_output.py develop

The script fills a throwaway database with posts, episodes and corner cases, requests
the pages, filtered lists and feeds with both versions, prints every difference and
exits with 1 if there is one. It takes about 15 seconds. CSRF tokens, timestamps and
signatures are ignored. The database is SQLite unless the ``CAST_TEST_DB*`` variables
name an empty PostgreSQL database.

With ``--settings mysite.settings``, run in the environment of a site, it requests the
pages in that site's database instead, including its own templates and themes. Use a
copy of the database: rendering can store image renditions.

Podlove Performance Data
------------------------

To create local podcast data that exercises the Podlove player:

.. code-block:: bash

   $ cd example
   $ uv run python scripts/create_podlove_perf_data.py --episodes 5 --transcripts 200

This creates a podcast at ``/show/`` with multiple episodes and transcript
payloads to profile list and detail pages. Increase ``--transcripts`` to mimic
heavier payloads. If a child of the selected site root already uses the slug,
delete that fixture or pick a different ``--slug`` value. A failed run rolls
back its pages and media records and removes the files it uploaded, so the
same command can be retried.

When using ``cast.devdata.generate_blog_with_media`` directly, pass nonnegative
integer counts for posts and media. Podcast seeds with episodes require at
least one audio enclosure. Invalid counts are rejected before any pages or
media are created. A zero video count leaves the MP4 fixture unopened.

.. note::

   The Podlove subscribe button bundle is a vendored, minified asset (upstream
   last updated in 2019). If you apply a local patch for layout stability, add a
   short header comment with the upstream URL and patch date, and record the
   change in release notes.

.. _Running Tests:

Running Tests
=============

Python Tests
------------

Run the Python test suite:

.. code-block:: bash

   $ just test
   # or directly: uv run pytest -n 4 --cov --cov-report=

``just test`` uses four workers and enforces 100% coverage. Use ``just test-serial``
for debugging failures that depend on test order.

Run only the intentionally slower integration/dev-surface checks:

.. code-block:: bash

   $ just test-slow
   # or directly: uv run pytest -m slow

Run only the faster non-slow tests:

.. code-block:: bash

   $ just test-fast
   # or directly: uv run pytest -m "not slow"

For specific tests:

.. code-block:: bash

   $ just test-one tests/models/posts_test.py::TestPostModel::test_post_slug

Test Coverage
~~~~~~~~~~~~~

Generate a coverage report:

.. code-block:: bash

   $ just coverage

This runs the tests with coverage and opens the HTML report in your browser.

Or manually:

.. code-block:: bash

   $ uv run pytest -n 4 --cov --cov-report=
   $ uv run coverage html
   $ open htmlcov/index.html

Test Database Management
~~~~~~~~~~~~~~~~~~~~~~~~

Each parallel worker uses ``tests/test_database.sqlite3_gw0`` (through ``_gw3``)
with its own ``.fingerprint``. Worker-local temporary directories also isolate media
publication locks; subprocesses inherit the same directory and keep testing real
lock contention. The serial fallback uses ``tests/test_database.sqlite3``.
The test database is reused between test runs for performance
(``--reuse-db``) and is built directly from the models rather than by applying migrations
(``--no-migrations``). Nothing updates the schema of a database that already exists, so it goes
stale whenever the models change - when you add a cast migration, switch branches, or upgrade a
dependency such as Wagtail that ships migrations of its own.

You do not have to clean that up by hand. ``tests/conftest.py`` records a fingerprint of every
installed app's migration files next to the database in
``tests/test_database.sqlite3.fingerprint`` (or the worker-specific counterpart). When the fingerprint no longer matches, the database
file is deleted at the start of the run and pytest-django creates a fresh one. Recreating it takes
a few seconds, and a run where nothing changed pays only the cost of hashing the migration files.

To force a rebuild anyway - for instance after tests left unwanted rows behind - delete the file
or use pytest's own flag:

.. code-block:: bash

   $ uv run pytest --create-db

If you see widespread 404s or IntegrityErrors in tests (especially around Wagtail page URLs),
Wagtail's site-root path cache or leftover pages from an interrupted run may be to blame rather
than the schema. Recreating the database as shown above resets both.

Because the suite never applies a migration, a migration that does not apply cleanly would go
unnoticed. The ``migrations-oldest`` and ``migrations-latest`` tox environments cover that by
running the full migration graph against an empty throwaway database, once with the oldest
supported dependency combination (Django 5.2, Wagtail 7.0) and once with the newest:

.. code-block:: bash

   $ uv run tox -e migrations-oldest,migrations-latest

PostgreSQL Lock Tests (Optional Locally)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Normal ``just check`` and default tox environments use SQLite. Contributors do
not need PostgreSQL or Docker installed. Concurrency cases requiring real
PostgreSQL row locks skip on SQLite. These include glossary imports competing
for one cross-term variant: the later import reports a validation conflict,
while imports for other podcasts can proceed independently.

``just check-postgres`` runs those cases plus the publication-policy and editor
publication-lock modules against a local PostgreSQL server (configure the
``CAST_TEST_DB_*`` variables). The manual-only GitHub Actions workflow has an
equivalent ``postgres-locks`` matrix job with a disposable PostgreSQL 17 service
container (Python 3.12, Django 6.1, Wagtail 8, ten-minute timeout); it runs only
on dispatch. Neither repeats the full test matrix or requires a permanent database.

To run the same checks locally, optionally start a disposable PostgreSQL server
(or a PostgreSQL 17 Docker container) and run:

.. code-block:: bash

   $ uv run tox -e postgres,postgres-wagtail81

This opt-in environment installs its own PostgreSQL driver. Defaults are host
``127.0.0.1``, port ``5432``, user/password ``postgres`` and database
``cast_postgres_tests``. Override these with ``CAST_TEST_DB_HOST``,
``CAST_TEST_DB_PORT``, ``CAST_TEST_DB_USER``, ``CAST_TEST_DB_PASSWORD`` and
``CAST_TEST_DB``. Use only a disposable test database: each pytest command
recreates it, and the role must be able to create databases. Public/private
test media remain isolated under ``.tox`` for each environment.

Each environment runs the editor schedule-approval race, publication-policy,
editor publication-lock, editor creation parent-authority and episode-numbering
tests, candidate voice-reference deduplication, chapter synchronization,
transcript/glossary races, and the isolated v3 adapter races.
They also run the two-connection comment training/deletion snapshot regression
and reply/author-action races. The snapshot regression runs on SQLite in the
regular suite too, using real independent committed connections.
Numbering tests use two committed connections: the second first-publication
waits on the podcast counter lock, while another podcast can publish before the
first transaction is released. They check revision/live numbers and counter
preservation on republish. Every command loads a pytest guard that fails before
collection if the selected backend is not PostgreSQL, so a SQLite fallback
cannot silently skip the lock tests.

Publication rollback tests
~~~~~~~~~~~~~~~~~~~~~~~~~~

``tests/publication_test.py`` injects database errors after the real numbered
page save and after a scheduled rejection audit row is inserted. Transaction-aware
tests verify persisted counter, revision content, live pointers and audit state
roll back, then retry from freshly loaded rows. Scheduled failures retain their
approval for retry and stop that command invocation; a healthy rerun logs one
rejection and publishes the valid due sibling. These tests run on SQLite and in
both PostgreSQL tox environments.

Test Media Files
~~~~~~~~~~~~~~~~

Uploads created by the suite land in a directory that belongs to a single test session.
``tests/conftest.py`` points ``MEDIA_ROOT`` and ``CAST_PRIVATE_MEDIA_ROOT`` at pytest's
per-session temporary directory, so nothing is written into the checkout and no run
deletes another run's files. Set ``CAST_TEST_MEDIA_ROOT`` and
``CAST_TEST_PRIVATE_MEDIA_ROOT`` to use fixed paths instead; every tox environment does
that to get a stable directory of its own under ``.tox``, and such a directory is wiped
at the start and end of the session because the next run reuses it.

Private ``FileField`` columns - the contributor voice-reference clip and the transcript
speakers and corrections sidecars - resolve their storage once, while the model class is created, so they
cannot follow a settings override. The fixture rebinds them to the session's private root
and restores them afterwards.

Media files are therefore no longer a reason to avoid running two test sessions at once.
The reused test database still is: two plain ``pytest`` runs share
``tests/test_database.sqlite3`` and fail with ``database is locked``. Give the second run
its own database to run both at the same time. Parallel sessions share the
``_gw*`` worker files and need distinct base paths too; each worker keeps its
own fingerprint. A session may also drop a stale serial database:

.. code-block:: bash

   $ CAST_TEST_DB=/tmp/cast-second-run.sqlite3 uv run pytest

JavaScript Tests
----------------

Run JavaScript tests with Vitest:

.. code-block:: bash

   $ just js-test
   $ just js-test-watch
   $ just js-coverage
   # or directly:
   $ cd javascript
   $ npx vitest run

Coverage uses the ``@vitest/coverage-v8`` provider and writes an HTML report to the
gitignored ``javascript/coverage/`` directory.

Type-check the TypeScript sources with ``tsc --noEmit``:

.. code-block:: bash

   $ just js-typecheck
   # or directly:
   $ cd javascript
   $ npm run typecheck

Vite and Vitest only strip types, so this is the only command that actually checks them.
``just check-javascript`` runs this check for sources and tests alongside ``npm test``. Run both checks
before submitting JavaScript changes.

Build shipped JavaScript assets:

.. code-block:: bash

   $ just js-build-comments
   # or directly:
   $ cd javascript
   $ npm run build:comments

Testing Multiple Django/Wagtail Versions
----------------------------------------

Use tox to test against multiple Django and Wagtail versions:

.. code-block:: bash

   $ just tox
   # use a different worker count when needed
   $ just tox 4
   # or directly: uv run tox p -p 6

To test a specific environment:

.. code-block:: bash

   $ uv run tox -e py312-django52-wagtail70

Each environment keeps its own database, public media root, and private media root under ``.tox``
(see `Test Media Files`_). This isolation lets the default ``just tox`` recipe safely run six
environments concurrently without one test session deleting another's uploaded files. ``uv run tox -e migrations-oldest,migrations-latest``
checks that the migration graph applies to an empty database at both ends of the supported dependency
range, and ``uv run tox -e cleanup`` removes every test database and media root.

The ``django61``, ``wagtail80``, and ``wagtail81`` environments also make deprecation warnings visible: they run
pytest with ``-W default::DeprecationWarning -W default::PendingDeprecationWarning`` (through
``PYTEST_ADDOPTS``) and set a matching ``PYTHONWARNINGS``. The newest supported Django and Wagtail
releases are where the next round of removals shows up first, and Django's
``RemovedInDjangoXXWarning`` classes are deprecation warnings, so these environments end with a
warnings summary that the rest of the matrix - and a plain ``pytest`` run - suppress through the
``filterwarnings`` list in ``pyproject.toml``. The warnings do not fail the run. Treat a new one
coming from ``src/cast`` as work to schedule before the framework release that removes the API, and
ignore third-party noise until the whole matrix is quiet enough to turn deprecations into errors.
Wagtail 8.1 is the newest explicitly tested branch. ``just check-compatibility`` runs
``py311-django52-wagtail81`` and ``py314-django61-wagtail81`` alongside the retained
``py314-django61-wagtail80`` and ``py315-django61-wagtail80`` environments, so the
same summary shows up there. Both Wagtail 8 factors run the isolated v3 experiment
in a separate process after the regular suite. The manual-only Actions quality job pins
Wagtail 8.0.2 and 8.1.1 exactly and enforces 100% coverage on each; tox factors
resolve the latest patch within their respective branches. PostgreSQL publication and row-lock
checks also run on both branches via ``postgres`` (8.0) and ``postgres-wagtail81``;
these opt-in tox environments require a running PostgreSQL server.

Code Quality
============

Run all quality checks (linting, type checking, isolated collection, and tests) in one command:

.. code-block:: bash

   $ just check

This runs ``just lint``, ``just typecheck``, ``just check-messages``, ``just check-collect``,
``just check-oldest``, and ``just test`` followed by JavaScript type checks, tests, build verification and audit, a docs
build, and runtime/advisory-floor dependency audits, stopping on first failure.
``just check-collect`` uses an isolated
environment with only the ``test`` dependency group and the ``markdown`` extra,
without changing the development ``.venv``. This catches unconditional imports
of dev-only packages during collection, like the compatibility tox jobs. It does
not exercise imports inside test functions; run tox for that coverage.
``just check-oldest`` starts django-cast in the ``py311-django52-wagtail70`` tox
environment and runs the tests of the code that queues tasks: Wagtail 7.0
requires django-tasks 0.7, which lacks parts of the current API.

GitHub Actions workflows are manual-only (``workflow_dispatch``); pushes and pull
requests do not run CI. Qualify locally. In addition to ``just check``, run:

.. code-block:: bash

   $ just check-compatibility  # six former dependency-compatibility combinations
   $ just check-python         # Python 3.13; other versions covered above
   $ just check-postgres       # both locking suites; needs local PostgreSQL

The matrix recipes use isolated tox environments and require the corresponding
Python interpreters (3.11 through 3.15). ``just check`` also needs Node.js, npm,
and ffmpeg. Advisory floors live in ``scripts/advisory-floors.txt``, shared by the
local audit and the manual workflow. Report unavailable services explicitly;
do not substitute hosted Actions for blocked local checks.

Test dependencies are declared once in ``pyproject.toml``'s ``test`` group.
The ``dev`` group includes it and tox installs it via ``dependency_groups``.
Playwright remains dev-only; the optional comment browser journey skips cleanly
when it is absent. To run it with Playwright and Chromium installed, use
``CAST_RUN_BROWSER=1 uv run pytest tests/comments/comment_browser_test.py``.

The isolated collect check and ``just check-oldest`` need a warm uv cache or
network access. If only creating their environments is blocked, run the remaining ``just check`` recipes
separately, report that limitation, and have the integrator run
the dependency-compatibility tox environments. Qualify locally before pushing;
do not wait for or re-run paid GitHub Actions.

Linting and Formatting
----------------------

Django-cast uses Ruff for code formatting and linting. The project is configured with:

- Line length: 119 characters
- Black-compatible formatting
- Import sorting (the ``I`` rules, so the ``[tool.ruff.lint.isort]`` options apply)

The lint rule selection is pinned in ``pyproject.toml`` (``[tool.ruff.lint] select``)
so the lint gate does not depend on the installed Ruff version. Pre-commit's Ruff hook
reads the same configuration, so ``just lint`` and ``pre-commit`` agree.

Format your code:

.. code-block:: bash

   $ just lint

Fix linting issues:

.. code-block:: bash

   $ uv run ruff format .
   $ uv run ruff check --fix .

Pre-commit Hooks
----------------

Set up pre-commit hooks to automatically check code quality:

.. code-block:: bash

   $ pre-commit install

Run all hooks manually:

.. code-block:: bash

   $ just pre-commit
   # or directly: pre-commit run --all-files

The pre-commit configuration includes:

- Ruff formatting and linting
- djhtml template formatting
- Trailing whitespace removal
- End-of-file fixes
- YAML validation

Type Checking
=============

Run mypy for static type checking:

.. code-block:: bash

   $ just typecheck
   # or directly: uv run mypy

The project uses type hints throughout the codebase. When adding new code, please include appropriate type annotations.

Configuration for mypy is in ``pyproject.toml``. Key settings include:

- ``python_version = "3.11"``
- ``ignore_missing_imports = true``
- ``plugins = ["mypy_django_plugin.main"]``

Building Documentation
======================

The documentation uses Sphinx with the Furo theme.

Building Locally
----------------

Build the documentation:

.. code-block:: bash

   $ just docs

Or manually:

.. code-block:: bash

   $ make -C docs clean
   $ make -C docs html

View the built documentation:

.. code-block:: bash

   $ open docs/_build/html/index.html

Documentation Standards
-----------------------

- Use reStructuredText format for documentation files
- Include code examples where appropriate
- Document all public APIs
- Keep documentation up-to-date with code changes

Writing Documentation
---------------------

When adding new features:

1. Update relevant .rst files in the ``docs/`` directory
2. Add docstrings to new Python functions/classes
3. Include usage examples
4. Update the changelog if applicable

Package Building
================

Django-cast uses the ``uv_build`` backend (not hatchling). Configuration is in ``pyproject.toml``:

- Build backend: ``uv_build``
- Source layout: ``src/cast/``
- Module configuration: ``module-root = "src"`` and ``module-name = "cast"``

To build the package locally:

.. code-block:: bash

   $ uv build

This creates wheel and source distributions in the ``dist/`` directory.

For the complete release process, see :doc:`/release`.

Development Workflow
====================

Branch Strategy
---------------

- ``main``: Stable releases only
- ``develop``: Active development
- Feature branches: Branch from ``develop`` for new features
- Hotfix branches: Branch from ``main`` for critical fixes

Making Changes
--------------

1. Create a feature branch from ``develop``
2. Make your changes
3. Add tests for new functionality
4. Run ``just check`` (linting, type checking, isolated collection, and tests in one command)
5. Update documentation
6. Open a pull request against ``develop`` (or, for maintainers, merge into ``develop`` after review)

Pull Request Guidelines
-----------------------

- Include a clear description of changes
- Reference any related issues
- Ensure all tests pass
- Maintain or improve code coverage
- Update documentation as needed
- Follow the existing code style

Debugging Tips
==============

Django Extensions
-----------------

The example project enables ``django-extensions`` in ``example/example_site/settings/dev.py`` (e.g. ``shell_plus``).

Optional Debug Toolbar
----------------------

If you want to use Django Debug Toolbar, add it to your environment and enable it in
``example/example_site/settings/local.py`` (which is imported from ``dev.py`` if present).

Logging
-------

Enable detailed logging during development:

.. code-block:: python

   LOGGING = {
       'version': 1,
       'disable_existing_loggers': False,
       'handlers': {
           'console': {
               'class': 'logging.StreamHandler',
           },
       },
       'loggers': {
           'cast': {
               'handlers': ['console'],
               'level': 'DEBUG',
           },
       },
   }

Common Issues
=============

Import Errors
-------------

Since the project uses src layout (``src/cast/``), ensure:

- The project is installed into your environment (``just install`` / ``uv sync``)
- Imports use ``cast`` (not ``src.cast``)
- PYTHONPATH includes src directory when needed

Database Migration Conflicts
----------------------------

When working with migrations:

1. Always create migrations on the latest ``develop`` branch
2. If conflicts occur, delete and recreate migrations
3. Squash migrations periodically to keep them manageable

Getting Help
============

- Open an issue on `GitHub <https://github.com/ephes/django-cast/issues>`_
- Check existing issues and pull requests
- Review the :doc:`contributing` guide
- Ask questions in discussions

Additional Resources
====================

- :doc:`/contributing` - Contribution guidelines
- `GitHub Repository <https://github.com/ephes/django-cast>`_
- `PyPI Package <https://pypi.org/project/django-cast/>`_
- `Example Project <https://github.com/ephes/django-cast/tree/main/example>`_

Frontend build maintenance
==========================

``just js-build-vite`` and the manual workflow both use
``scripts/build_frontend.sh`` for Vite build and publication. The publisher
stages and validates the flat inventory, installs assets before atomically
replacing the manifest, then attempts all obsolete-file removals. A cleanup
error reports that the manifest is live and lists the files still pending.
Fix the filesystem error and rerun the build to remove them. The publisher
checks Vite inputs before the build and again before publishing. If they
changed, rerun the build to publish the new sources. Changed assets must use
content-hashed filenames so an existing manifest can still serve its files
during publication. ``just js-build-all`` also builds the comments bundle.

``just verify-assets`` detects the relevant layout from the source directories
and reports missing expected outputs, including either half of a Bootstrap 5
JavaScript and SCSS build. Test modules use the
``*_test.py`` naming convention. The django-upgrade hook targets Django 5.2.

The Django asset freshness check in DEBUG mode skips source files or manifests
that disappear during a build or branch switch. Remaining comparable files can
still trigger ``cast.W001`` when the built assets are stale.

Remote styleguide configuration
===============================

Existing remote-demo configurations may need explicit media CDN origins in
``CAST_STYLEGUIDE_REMOTE_ALLOWED_ORIGINS``. Configured page origins are admitted
automatically; scraped markup cannot extend that list. Leave
``CAST_STYLEGUIDE_REMOTE_ALLOW_PRIVATE`` at its default ``False`` except for
trusted local development sources. Refused remote data uses synthetic demo
content. See :doc:`reference/settings` for response, schema and attempt limits.
