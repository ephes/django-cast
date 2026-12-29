# Repository Guidelines

## Project Structure & Module Organization
- `src/cast/`: Django/Wagtail app for blogging and podcasting with models, views, API, blocks, feeds, and templates.
- `tests/`: Pytest suite using `tests.settings` (set via `DJANGO_SETTINGS_MODULE`); mirrors app modules and holds fixtures.
- `docs/`: Sphinx documentation (`just docs` builds HTML).
- `javascript/`: Vite-based frontend with npm scripts for dev/build/test.
- `example/`: Example Django project for development (`just dev` runs it plus the Vite dev servers from `Procfile.dev`).

## Build, Test, and Development Commands
- List commands: `just --list` (or plain `just`).
- Install deps: `uv sync` (or `just install`).
- Run tests: `just test` (runs `uv run pytest -n 4 --cov --cov-report=` and `uv run coverage report`, and fails if coverage is below 100%); target specific tests with `just test-one tests/models/posts_test.py::TestPostModel::test_post_slug`.
- Type checks: `uv run mypy` (or `just typecheck`).
- Lint/format: `just lint` runs `ruff check --fix .` and `ruff format .` (line length 119).
- Translations: after changing translatable strings run `just messages` (needs GNU gettext), translate new entries in `src/cast/locale/de/LC_MESSAGES/django.po`, run it again and commit both `django.po` and `django.mo`; `just check-messages` fails on a stale pair.
- Coverage: `just coverage` runs tests with coverage and opens HTML report.
- Full matrix: `just tox` for multi-environment testing. `just check-compatibility` runs the six former dependency CI combinations; `just check-python` covers Python 3.13 (the remaining supported version); `just check-postgres` requires a local PostgreSQL service.
- All workflows are manual-only (`on: workflow_dispatch`); do not add automatic triggers or rely on Actions for qualification.
- Docs preview: `just docs` to rebuild Sphinx and open HTML locally.
- Pre-commit hooks: `just pre-commit` (runs `uv run pre-commit run --all-files`).
- Browser tests (`tests/**/*_browser_test.py`) are opt-in: `CAST_RUN_BROWSER=1 uv run pytest <file>` after `uv run playwright install chromium`; `just screenshot`/`just check-page` wrap `scripts/playwright_utils.py`.
- Run `just check` before delivery; it runs `just lint`, `just typecheck`, `just check-messages`, `just check-collect`, `just check-oldest`, and `just test` in sequence then JavaScript checks/build/audit, docs, runtime audit and advisory-floor audit; all must pass. Because `just test` enforces `fail_under = 100`, `just check` fails if coverage drops below 100%.
- `just check-collect` collects in an isolated environment with only the `test` dependency group and the `markdown` extra. It catches unconditional imports of dev-only packages (including Playwright). It needs a warm uv cache or network; if environment creation alone is blocked, run the other local gates separately, report the blocked collect check, and have the integrator run the dependency-compatibility tox environments.
- `just check-oldest` starts django-cast with the oldest supported versions (Python 3.11, Django 5.2, Wagtail 7.0 with django-tasks 0.7) and runs the tests of the code that queues tasks. Run it after changing that code; the same rule applies when its environment cannot be created.
- Do not consider a task done until `just check` passes (or the environment-creation exception above is explicitly handed off).

## Coding Style & Naming Conventions
- Python 3.11+ with 4-space indentation; prefer explicit typing—public functions and classes should be type-annotated.
- Imports and formatting follow Ruff (`E4, E7, E9, F, I`); avoid unused symbols and dead code.
- Modules/files use `snake_case`, classes `PascalCase`, functions/methods `snake_case`, Django settings/constants `UPPER_SNAKE_CASE`.
- Keep Django/Wagtail app boundaries clean: models in `models/`, API in `api/`, templates in `templates/cast/`.

## Testing Guidelines
- New behaviors need Pytest coverage under `tests/` in `*_test.py` modules (e.g. `tests/models/posts_test.py`);
  mirror module paths for discoverability.
- Tests run with coverage via `uv run pytest -n 4 --cov --cov-report=` and `uv run coverage report`; `fail_under = 100` is configured in `pyproject.toml`.
- Use `just test-serial` for order-dependent debugging; parallel workers keep separate databases and fingerprints.
- Maintain 100% test coverage for the Python test suite.
- Never replace `__file__` of a module under `src/cast` in a test. coverage.py reads it once per worker to decide
  whether to measure the module, and a foreign path drops the whole file from that worker: all tests pass, but the
  coverage is 99% in some random orders. Replace a module constant instead (`cast.checks.CAST_DIR`).
- Transcript evidence tests use synthetic bounded/counting readers; hashing admits
  10 MiB per public artifact and 30 MiB in aggregate for editor evidence only
  (`enforce_byte_budget=True`), without signing partial hashes; save() and public
  rendering hash complete artifacts.
- Signed voice choices include immutable audio storage names and duration; source
  replacement and candidate creation serialize through the audio row write lock.
- Podlove edit identities are nonnegative integer milliseconds (never booleans).
  Speaker application and segment review refuse duplicate rounded suggestion
  keys and ambiguous selected destinations before staging any file.
- Quickstart failure tests stub management commands; never delete an unowned project root.
- Candidate-reference deduplication tests use two independent committed connections;
  SQLite exercises the write-lock path, and PostgreSQL can run the same test.
- Do not deliver changes if coverage drops below 100%; add tests or adjust coverage exclusions only when justified.
- For regression proofs, add focused tests near the bug; prefer fixtures over inline setup to avoid duplication.
- Use `pytest -k "keyword"` or `just test-one path::node` for fast iteration.

## Commit & Pull Request Guidelines
- This repository uses **trunk-based development**: `develop` is the trunk. Integrate work in small, frequent commits to `develop`—either directly or via short-lived branches that fast-forward back into it. Avoid long-lived feature branches that drift from the trunk.
- Commit messages: short, imperative subjects; keep each commit scoped to a single logical change.
- Do not bump version numbers on every commit.
- Before committing, run `just check` (Python/JavaScript gates, isolated collection, docs, assets and security audits).
- Qualify changes locally before pushing; do not wait for or re-run paid GitHub Actions. For dependency/test-setup changes, also run the oldest and newest supported tox environments. Report any browser/PostgreSQL checks that could not run in the handoff.
- Before committing, verify whether documentation and release notes need updates; update `docs/` or `docs/releases/` when behavior changes.
- Update docs when adding features or changing behavior.
- When preparing a release, add a new file under `docs/releases/` and link it in `docs/releases/index.rst`.
- For ongoing changes, update `docs/releases/<current-version>.rst` when it is unreleased. If the current version is already tagged and no version bump is requested, record pending notes in `docs/releases/unreleased.rst` and link it first in `docs/releases/index.rst`. At the next bump, move those notes into `<next-version>.rst` and remove the standalone page and index entry. Check which case applies before writing. New notes use the matching section: "Upgrade actions", "Features", "Security and hardening", "Fixes", or "Internal"; anything an operator must do goes under "Upgrade actions".

## Releasing
- See `docs/release.rst` for the full release process (checks, JS build, tox, merge, GitHub release, PyPI publish).

## Build System
- Uses `uv_build` backend (NOT hatchling) with src layout (`src/cast/`).
- All imports reference `cast` (not `src.cast`).

## Important Notes
- Generated artifacts: avoid editing `docs/_build/`, `htmlcov/`, and built assets under `src/cast/static/` (edit sources in `javascript/` instead).
- Branches: `develop` is the trunk where all work happens; `main` (the GitHub default branch) only receives release merges from `develop` (see `docs/release.rst`). Never commit directly to `main`.
- Documentation at https://django-cast.readthedocs.io/
- Source at https://github.com/ephes/django-cast
- Local planning lives in `BACKLOG.md`; link open feature notes from there. Design documents live in
  `docs/design/`. Dated validation/handoff records of finished work stay in `backlog/` without index links.
- Before committing, bring `BACKLOG.md` and linked `backlog/` notes up to date with the current repo state:
  remove completed items from active sections and mark retained planning notes as implemented or historical.

## Sibling Repos

### Theme Repos (provide templates that extend django-cast)
- `../cast-bootstrap5` — Bootstrap 5 theme: templates in `cast_bootstrap5/templates/cast/bootstrap5/`
- `../cast-vue` — Vue.js theme: templates in `cast_vue/templates/cast/vue/`

### Consumer Sites (use django-cast as a dependency)
- `../homepage` — Production homepage site
- `../python-podcast` — Python podcast site

### When to Check Sibling Repos

**Always check theme repos** when changing:
- Template context variables (context processors, `get_context()` methods)
- Template block names or structure in base/core templates
- Feed URLs, view URLs, or URL naming
- CSS class names or HTML structure used in templates
- StreamField block rendering

**Always check consumer sites** when changing:
- Settings or configuration (new required settings, changed defaults)
- Model fields, migrations, or database schema
- Package dependencies or version requirements
- Management commands or CLI interfaces

### How to Check
1. Read the relevant templates/code in sibling repos to understand current usage
2. Make corresponding changes in sibling repos if needed
3. Note any sibling repo changes needed in the commit message or PR description

## Skills
- Playwright: `.claude/skills/playwright/SKILL.md` (repository-local; the opt-in `*_browser_test.py` tests and
  `scripts/playwright_utils.py`).
