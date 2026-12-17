---
name: playwright
description: Use Playwright for browser automation and django-cast's opt-in browser tests. Invoke when writing or running `*_browser_test.py` tests, taking theme screenshots, or checking pages for console errors.
allowed-tools: Bash(uv:*), Bash(npx:*), Bash(pytest:*), Bash(just:*), Read, Write, Edit, Glob, Grep
---

# Playwright in django-cast

Playwright (the plain `playwright` package, not `pytest-playwright`) is a
dev-only dependency in the `dev` group of `pyproject.toml`. Tests import it
only through `pytest.importorskip`; `just check-collect` catches an
unconditional import.

## Installation

```bash
uv sync                               # dev group includes playwright
uv run playwright install chromium
```

## Browser tests

The browser tests are the `tests/**/*_browser_test.py` files (for example
`tests/native_player_browser_test.py`, `tests/media_chooser_browser_test.py`,
`tests/comments/comment_browser_test.py`). They are opt-in:

```bash
CAST_RUN_BROWSER=1 uv run pytest tests/native_player_browser_test.py
```

`CAST_BROWSER_EXECUTABLE` points the tests at a specific Chromium binary.

A new browser test follows the existing files:

```python
import os

import pytest

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
pytestmark = pytest.mark.skipif(os.environ.get("CAST_RUN_BROWSER") != "1", reason="Opt-in real Chromium journey")


def test_blog_page_loads(live_server, blog):  # `blog` comes from tests/conftest.py
    # Resolve URLs (database queries) before sync_playwright() starts its event loop;
    # Django refuses ORM calls while one runs (SynchronousOnlyOperation).
    blog_url = live_server.url + blog.get_url()
    with playwright_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CAST_BROWSER_EXECUTABLE"))
        try:
            page = browser.new_page()
            response = page.goto(blog_url)
            assert response is not None and response.ok  # goto() does not raise on 404/500
            playwright_api.expect(page.get_by_text(blog.title).first).to_be_visible()
        finally:
            browser.close()
```

Pages come from pytest-django's `live_server` fixture or, without a server,
from routes the test answers itself (`page.route(...)`, see
`tests/native_player_browser_test.py`).

## Theme screenshots and page checks

`scripts/playwright_utils.py` (tests: `tests/scripts/playwright_utils_test.py`)
works against a running dev server; the justfile wraps it. If `/styleguide-blog/`
answers 404, create the reference site first with `just ensure-reference-site`:

```bash
just ensure-reference-site
just screenshot /styleguide-blog/ --theme bootstrap5 --viewport desktop
just screenshot-all /styleguide-blog/ --all-viewports
just check-page /styleguide-blog/        # console errors
just compare-page /styleguide-blog/      # HTML report across all themes
```

`--base-url` (before the subcommand, via `uv run python
scripts/playwright_utils.py --base-url ... <command>`) selects another server.

## Debugging

```bash
uv run playwright codegen http://localhost:8000   # record actions
uv run playwright show-trace trace.zip            # view a recorded trace
```

Waiting helpers: `page.wait_for_selector(".loading", state="hidden")`,
`page.wait_for_load_state("networkidle")`, `with page.expect_navigation(): ...`.
Tracing: `context.tracing.start(screenshots=True, snapshots=True)` before the
journey, `context.tracing.stop(path="trace.zip")` after it.
