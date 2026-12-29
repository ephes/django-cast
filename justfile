# Justfile for django-cast project development

# Default recipe - show available commands
default:
    @just --list

SLOPSCOPE_SPEC := env_var_or_default("SLOPSCOPE_SPEC", "slopscope")

# Install Python dependencies via uv
install:
    uv sync

# Log directory for dev server output (namespaced by repo path hash)
export CAST_LOG_DIR := "/tmp/cast-dev-" + `printf '%s' "$PWD" | md5 -q 2>/dev/null || printf '%s' "$PWD" | md5sum | head -c8`
# Dev server port (used by runserver, dev-status, dev-open)
export CAST_DEV_PORT := "8000"

# Run example app and Vite dev servers (Procfile.dev)
dev:
    uvx honcho start -f Procfile.dev

# Start dev server in a tmux session named cast-dev
dev-tmux:
    tmux new-session -d -s cast-dev 'just dev' 2>/dev/null || tmux attach -t cast-dev

# Tail a specific dev server log (django, vite-cast, vite-bs5, vite-vue)
dev-logs SERVICE="django":
    tail -f "$CAST_LOG_DIR/{{SERVICE}}.log"

# Show the dev log directory path
dev-logs-dir:
    @echo "$CAST_LOG_DIR"

# Check if dev server processes are running
dev-status:
    @echo "Log directory: $CAST_LOG_DIR"
    @if curl -sf http://localhost:{{CAST_DEV_PORT}}/cast/dev-health/ 2>/dev/null | grep -q '"status"'; then echo "Django: running (dev-health ok)"; elif curl -sf -o /dev/null -H 'Accept: text/html' http://localhost:{{CAST_DEV_PORT}}/admin/login/ 2>/dev/null; then echo "Django: running (dev-health unavailable)"; else echo "Django: not running"; fi
    @if tmux has-session -t cast-dev 2>/dev/null; then echo "tmux session: active"; else echo "tmux session: not found"; fi

# Open the dev server in the default browser
[macos]
dev-open:
    open http://localhost:{{CAST_DEV_PORT}}

[linux]
dev-open:
    xdg-open http://localhost:{{CAST_DEV_PORT}} 2>/dev/null || echo "Open http://localhost:{{CAST_DEV_PORT}} in your browser"

# Run Python/JavaScript quality gates, docs, asset verification and security audits
check:
    just lint
    just typecheck
    just check-messages
    just check-collect
    just check-oldest
    just test
    just check-javascript
    just check-docs
    just audit-dependencies
    just audit-floors

# Collect without dev-only packages, like tox; needs a warm uv cache or network.
# If environment creation is blocked, report it and run the other local gates separately;
# the dependency-compatibility tox environments remain the full test check.
check-collect:
    uv run --isolated --no-default-groups --group test --extra markdown pytest --collect-only -q

# Start with the oldest supported Python, Django, Wagtail and django-tasks, and run the tests of the tasks.
# Wagtail 7.0 needs django-tasks 0.7, whose API differs. Needs a warm uv cache or network, like check-collect.
check-oldest:
    uvx --from tox==4.61.2 --with tox-uv==1.36.0 tox -e py311-django52-wagtail70 -- tests/conversion_test.py tests/draft_renditions_test.py tests/mediahelm_test.py tests/photos_test.py tests/post_renditions_test.py tests/replaced_image_test.py tests/video_tasks_test.py tests/newsletter tests/voxhelm

# Run the full test suite with coverage enforcement (fail if <100%)
test:
    uv run pytest -n 4 --cov --cov-report=
    uv run coverage report

# Serial fallback for debugging order-dependent failures
test-serial:
    uv run coverage run -m pytest
    uv run coverage report

# Run only fast tests (exclude tests marked as slow)
test-fast:
    uv run pytest -m "not slow"

# Run only intentionally slow tests
test-slow:
    uv run pytest -m slow

# Audit the exact runtime dependency resolution, including optional extras
audit-dependencies:
    #!/usr/bin/env bash
    set -euo pipefail
    runtime_requirements="$(mktemp "${TMPDIR:-/tmp}/django-cast-runtime.XXXXXX")"
    trap 'rm -f "$runtime_requirements"' EXIT
    # --locked rejects a stale ignored lock instead of auditing an outdated resolution.
    uv export --locked --all-extras --no-dev --no-hashes --no-emit-project > "$runtime_requirements"
    uvx --from pip-audit==2.10.1 pip-audit --requirement "$runtime_requirements" --no-deps --disable-pip --strict

# Run a specific test (pass path or node id)
test-one TARGET:
    uv run pytest {{TARGET}} -v

# Run type checks with mypy
typecheck:
    # django-stubs imports the settings module (tests.settings, kept out of the
    # shipped package) at runtime, so the repo root must be on PYTHONPATH.
    PYTHONPATH="{{justfile_directory()}}" uv run mypy

# Run linting and formatting with ruff
lint:
    uv run ruff check --fix .
    uv run ruff format .

# Regenerate the German catalog (django.po) and compile django.mo; commit both
messages:
    uv run python scripts/messages.py

# Fail if the committed catalog no longer matches the sources (needs GNU gettext)
check-messages:
    uv run python scripts/messages.py --check

# Run tests with coverage and open HTML report
[macos]
coverage:
    uv run pytest -n 4 --cov --cov-report=
    uv run coverage html
    open htmlcov/index.html

[linux]
coverage:
    uv run pytest -n 4 --cov --cov-report=
    uv run coverage html
    xdg-open htmlcov/index.html 2>/dev/null || echo "Open htmlcov/index.html in your browser"

# Build documentation and open in browser
[macos]
docs:
    uv run make -C docs clean
    uv run make -C docs html
    open docs/_build/html/index.html

[linux]
docs:
    uv run make -C docs clean
    uv run make -C docs html
    xdg-open docs/_build/html/index.html 2>/dev/null || echo "Open docs/_build/html/index.html in your browser"

# Run all pre-commit hooks
pre-commit:
    uv run pre-commit run --all-files

# Run tox environments in parallel (pass a worker count or "auto" to override)
tox parallelism="6":
    uv run tox p -p {{parallelism}}

# Run JavaScript tests (Vitest)
js-test:
    cd javascript && npm test

# Run JavaScript tests in watch mode
js-test-watch:
    cd javascript && npm run test:watch

# Run JavaScript tests with coverage
js-coverage:
    cd javascript && npm run coverage

# Type-check the TypeScript sources and tests
js-typecheck:
    cd javascript && npm run typecheck

# Build shipped comment JS at src/cast/static/fluent_comments/js/ajaxcomments.js
js-build-comments:
    cd javascript && npm run build:comments

# Build Vite assets and copy to src/cast/static/cast/vite/
js-build-vite:
    bash scripts/build_frontend.sh

# Build all shipped JS artifacts
js-build-all:
    just js-build-vite
    just js-build-comments

# Show shipped django-cast frontend bundle sizes
js-bundles *ARGS:
    @uv run --with rich python scripts/show_bundle_sizes.py {{ARGS}}

# Check if built JS/CSS assets are up-to-date with source
verify-assets:
    uv run python scripts/check_asset_freshness.py

# Prefetch styleguide demo data and media
styleguide-prefetch *ARGS:
    uv run python example/manage.py styleguide_prefetch {{ARGS}}

# Create/update reference site with demo content
ensure-reference-site *ARGS:
    uv run python example/manage.py ensure_reference_site {{ARGS}}

# Take a screenshot of a page (requires running dev server)
screenshot PATH *ARGS:
    uv run python scripts/playwright_utils.py screenshot {{PATH}} {{ARGS}}

# Screenshot all themes for a page
screenshot-all PATH *ARGS:
    uv run python scripts/playwright_utils.py screenshot-all {{PATH}} {{ARGS}}

# Check a page for console errors
check-page PATH *ARGS:
    uv run python scripts/playwright_utils.py check-page {{PATH}} {{ARGS}}

# Generate HTML comparison report across all themes
compare-page PATH *ARGS:
    uv run python scripts/playwright_utils.py compare-page {{PATH}} {{ARGS}}

# Count lines of code in the repository (by language + by top-level folder)
loc:
    uv run --prerelease allow --with "{{SLOPSCOPE_SPEC}}" --with rich slopscope .

# The six dependency combinations previously exercised by Actions.
check-compatibility:
    uvx --from tox==4.61.2 --with tox-uv==1.36.0 tox p -p 2 -e py311-django52-wagtail70,py312-django60-wagtail7latest,py314-django61-wagtail80,py315-django61-wagtail80,py311-django52-wagtail81,py314-django61-wagtail81

# Python 3.13 complements the 3.11/3.12/3.14/3.15 compatibility matrix.
check-python:
    uvx --from tox==4.61.2 --with tox-uv==1.36.0 tox -e py313-django61-wagtail81

# Requires a local PostgreSQL service; configure CAST_TEST_DB_* as needed.
check-postgres:
    uvx --from tox==4.61.2 --with tox-uv==1.36.0 tox -e postgres,postgres-wagtail81

check-javascript:
    cd javascript && npm ci
    just js-typecheck
    just js-test
    just js-build-all
    git diff --exit-code -- src/cast/static/cast/vite src/cast/static/fluent_comments/js/ajaxcomments.js
    cd javascript && npm audit --package-lock-only --include=dev

check-docs:
    uv run make -C docs clean
    uv run make -C docs html

# Audit each supported security boundary independently (Django branches conflict).
audit-floors:
    #!/usr/bin/env bash
    set -euo pipefail
    requirement_file="$(mktemp "${TMPDIR:-/tmp}/django-cast-floor.XXXXXX")"
    trap 'rm -f "$requirement_file"' EXIT
    while IFS= read -r requirement; do
        test -n "$requirement" || continue
        printf '%s\n' "$requirement" > "$requirement_file"
        uvx --from pip-audit==2.10.1 pip-audit --requirement "$requirement_file" --no-deps --disable-pip --strict
    done < scripts/advisory-floors.txt
