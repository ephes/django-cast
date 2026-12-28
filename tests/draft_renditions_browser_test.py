"""Opt-in: CAST_RUN_BROWSER=1 uv run pytest tests/draft_renditions_browser_test.py -v.

Run it on PostgreSQL (CAST_TEST_DB_*): with SQLite in memory, the threads of the live server lock each other out.
"""

import os

import pytest
from django.urls import reverse
from django_tasks.backends.dummy import DummyBackend

from tests.draft_renditions_test import body
from tests.post_renditions_test import empty_cache, make_image, worker  # noqa: F401 (fixtures)

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
expect = playwright_api.expect
sync_playwright = playwright_api.sync_playwright

PREVIEW = "document.querySelector('#w-preview-iframe').contentWindow"


@pytest.fixture
def queue(worker, monkeypatch):  # noqa: F811
    """Collect the tasks of all threads: the live server has task backends of its own."""
    tasks = []
    enqueue = DummyBackend.enqueue

    def record(self, task, args, kwargs):
        tasks.append((task, args, kwargs))
        return enqueue(self, task, args, kwargs)

    monkeypatch.setattr(DummyBackend, "enqueue", record)
    return tasks


def run(queue):
    while queue:
        task, args, kwargs = queue.pop(0)
        task.func(*args, **kwargs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(os.environ.get("CAST_RUN_BROWSER") != "1", reason="Opt-in real Chromium journey")
def test_the_editor_keeps_working_while_the_worker_scales_a_new_image(
    client,
    pg_editor_actors,
    request,
    settings,
    live_server,
    monkeypatch,
    queue,
):
    admin_user, _ = pg_editor_actors
    admin_user.is_superuser = True
    admin_user.save()
    post = request.getfixturevalue("post")
    post.body = body(regular=[make_image(f"photo-{number}.jpg") for number in range(8)])
    post.save()
    post.save_revision()
    run(queue)
    make_image("added.jpg")
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.db"
    client.force_login(admin_user)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CAST_BROWSER_EXECUTABLE"))
        try:
            context = browser.new_context(viewport={"width": 1700, "height": 1000})
            session = client.cookies[settings.SESSION_COOKIE_NAME].value
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": session, "url": live_server.url}])
            page = context.new_page()
            errors, failed = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda response: failed.append(response.url) if response.status >= 500 else None)
            page.goto(live_server.url + reverse("wagtailadmin_pages:edit", args=(post.pk,)))
            page.locator('[aria-label="Toggle preview"]').first.click()
            preview = page.frame_locator("#w-preview-iframe")
            expect(preview.locator("picture")).to_have_count(8, timeout=15000)
            # Wagtail takes the state that later changes are compared with a few seconds after loading.
            page.wait_for_timeout(4000)
            page.evaluate(f"{PREVIEW}.scrollTo(0, 600)")

            chooser = page.locator("[data-streamfield-child] .image-chooser:not(.blank)").first
            chooser.scroll_into_view_if_needed()
            chooser.locator('[data-w-dropdown-target="toggle"]').click()
            page.locator(".tippy-box [data-chooser-action-choose]:visible").click()
            page.locator(".modal-body a", has_text="added.jpg").first.click()

            waiting = preview.locator('img[src$="#cast-pending"]')
            expect(waiting).to_have_count(1, timeout=15000)
            notice = preview.locator('p[role="status"]')
            expect(notice).to_be_visible()
            page.locator("#id_title").fill("written while waiting")
            page.wait_for_timeout(2000)
            assert len(queue) == 1, "autosave queues nothing twice"
            page.evaluate(f"{PREVIEW}.sameDocument = true")
            scrolled = page.evaluate(f"{PREVIEW}.scrollY")

            run(queue)
            expect(waiting).to_have_count(0, timeout=15000)
            expect(notice).to_have_count(0)
            assert page.evaluate(f"{PREVIEW}.sameDocument"), "the preview is not loaded again"
            assert scrolled > 0 and abs(page.evaluate(f"{PREVIEW}.scrollY") - scrolled) < 20
            expect(preview.locator("picture")).to_have_count(8)

            page.locator("#id_title").fill("written afterwards")
            page.wait_for_timeout(2500)
            post.refresh_from_db()
            assert post.latest_revision.content["title"] == "written afterwards"
            assert errors == failed == []
        finally:
            browser.close()
