"""Opt-in: CAST_RUN_BROWSER=1 uv run pytest tests/phone_browser_test.py -v.

What editors and visitors see on a phone: messages in the long window for audio, headings, German texts.
"""

import os
from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse

from cast.models import Audio
from cast.views.media import reindex

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
expect = playwright_api.expect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.environ.get("CAST_RUN_BROWSER") != "1", reason="Opt-in real browser journey"),
]
MEMO = {"name": "Memo.m4a", "mimeType": "audio/mp4", "buffer": b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32}
COVER = {"name": "Cover.png", "mimeType": "image/png", "buffer": b"\x89PNG"}


@pytest.fixture
def edit_path(pg_editor_actors, request, client, settings, monkeypatch, mocker, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    settings.CAST_MEDIA_UPLOAD_LOCK_DIR = str(tmp_path / "locks")  # several uploads in a row
    settings.LANGUAGE_CODE = "de"
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.db"
    mocker.patch("cast.models.audio.Audio._get_audio_duration", return_value=timedelta(seconds=1))
    post = request.getfixturevalue("post")
    post.body = [{"type": "overview", "value": [{"type": "audio", "value": None}]}]
    post.save()
    post.save_revision()
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    client.force_login(pg_editor_actors[0])
    path = reverse("wagtailadmin_pages:edit", args=(post.pk,))
    assert client.get(path).status_code == 200
    return path


@pytest.fixture(params=["chromium", "webkit"])
def phone(request, edit_path, client, settings, live_server):
    with playwright_api.sync_playwright() as playwright:
        browser_type = getattr(playwright, request.param)
        if not Path(browser_type.executable_path).exists():
            pytest.skip(f"uv run playwright install {request.param}")
        browser = browser_type.launch()
        try:
            context = browser.new_context(viewport={"width": 393, "height": 659}, has_touch=True, locale="de-DE")
            session = client.cookies[settings.SESSION_COOKIE_NAME].value
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": session, "url": live_server.url}])
            page = context.new_page()
            page.browser_errors = []
            page.on("pageerror", lambda error: page.browser_errors.append(str(error)))
            yield page
            assert page.browser_errors == []
        finally:
            browser.close()


def screenshot(page, name):
    if folder := os.environ.get("CAST_BROWSER_SCREENSHOTS"):
        page.wait_for_timeout(400)
        browser = page.context.browser.browser_type.name
        page.screenshot(path=f"{folder}/{browser}-{name}.png")


def open_upload(page, url):
    page.goto(url)
    page.locator(".audio-chooser [data-chooser-action-choose]").last.click()
    form = page.locator(".modal-body form.media-upload")
    page.locator(".modal-body #tab-label-upload").click()
    expect(form).to_be_visible()
    return form


def test_a_refused_file_and_a_missing_title_come_into_view(phone, live_server, edit_path):
    form = open_upload(phone, live_server.url + edit_path)
    form.locator('[name$="-mp3"]').set_input_files(MEMO)
    form.locator("button[type=submit]").click()
    message = form.locator(".error-message")
    expect(message).to_contain_text("MP3-Audio: Die Datei muss eine dieser Endungen haben")
    expect(message).to_be_in_viewport(ratio=1)
    screenshot(phone, "refused")

    form.locator('[name$="-title"]').fill("")
    form.locator("button[type=submit]").click()
    message = form.locator("li").filter(has=phone.locator('[name$="-title"]')).locator(".error-message")
    expect(message).to_be_in_viewport(ratio=1)
    screenshot(phone, "no-title")

    form.locator('[name$="-title"]').fill("Memo")
    phone.route(f"**{reverse('castaudio:chooser_upload')}", lambda route: route.fulfill(status=500))
    form.locator("button[type=submit]").scroll_into_view_if_needed()
    form.locator("button[type=submit]").click()
    expect(form.locator(".help-critical")).to_be_in_viewport(ratio=1)


def test_one_field_takes_every_format(phone, live_server, edit_path, settings):
    settings.CAST_AUDIO_UPLOAD_SINGLE_FILE = True
    form = open_upload(phone, live_server.url + edit_path)
    file = form.locator('input[type="file"]')
    expect(file).to_have_count(1)
    # Without the folded details the whole form fits on the screen.
    expect(form.locator("button[type=submit]")).to_be_in_viewport(ratio=1)
    screenshot(phone, "one-field")
    form.locator("summary").click()
    expect(form.locator('[name$="-chaptermarks"]')).to_be_visible()
    widths = [form.locator(f'[name$="-{name}"]').bounding_box()["width"] for name in ("title", "subtitle")]
    assert widths[0] == widths[1]
    screenshot(phone, "one-field-details")
    form.locator('[name$="-chaptermarks"]').fill("no time")
    file.set_input_files(COVER)
    form.locator("button[type=submit]").click()
    expect(form.locator(".error-message").first).to_contain_text("nicht als Podcast-Audio verwenden")
    expect(form.locator(".error-message").first).to_be_in_viewport(ratio=1)
    # The other message is not hidden in the folded part.
    expect(form.locator(".error-message").nth(1)).to_be_visible()
    screenshot(phone, "one-field-refused")
    form.locator('[name$="-chaptermarks"]').fill("")
    file.set_input_files(MEMO)
    form.locator("button[type=submit]").click()
    expect(phone.locator(".modal-body")).to_have_count(0)
    expect(phone.locator(".audio-chooser .title")).to_have_text("Cover.png")
    assert Audio.objects.get().file_formats == "m4a"


@pytest.mark.parametrize("kind", ["castaudio", "castvideo", "cast-transcript"])
def test_the_menu_button_does_not_cover_the_heading(phone, live_server, kind):
    phone.goto(live_server.url + reverse(f"{kind}:index"))
    heading = phone.locator("h1")
    expect(heading).to_be_in_viewport(ratio=1)
    screenshot(phone, f"{kind}-list")
    # What is on top at the first letter belongs to the heading.
    assert heading.evaluate("""heading => {
        const range = document.createRange();
        range.selectNodeContents(heading.lastChild);
        const box = [...range.getClientRects()].find(rect => rect.width > 1);
        return heading.contains(document.elementFromPoint(box.left + 2, box.top + box.height / 2));
    }""")


def test_the_list_searches_while_typing(phone, live_server, edit_path, admin_user):
    for title in ("Interview", "Trailer"):
        reindex(Audio.objects.create(user=admin_user, title=title))
    phone.set_viewport_size({"width": 1280, "height": 720})
    phone.goto(live_server.url + reverse("castaudio:index"))
    titles = phone.locator("#media-results td.title")
    expect(titles).to_have_count(2)
    screenshot(phone, "list-desktop")
    phone.locator("#id_q").press_sequentially("Interview")
    expect(titles).to_have_text(["Interview"])


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize(("language", "text"), [("de", "Das ist ein RSS-Feed."), ("en", "This is an RSS feed.")])
def test_an_opened_feed_explains_itself_in_its_language(phone, live_server, episode, settings, kind, language, text):
    if phone.context.browser.browser_type.name == "chromium":
        pytest.skip("Chromium shows the source of a feed and ignores its stylesheet")
    settings.LANGUAGE_CODE = language
    kwargs = {"slug": episode.blog.slug, "audio_format": "m4a"}
    phone.goto(live_server.url + reverse(f"cast:podcast_feed_{kind}", kwargs=kwargs))
    expect(phone.locator(".banner")).to_contain_text(text)
    expect(phone.locator("html")).to_have_attribute("lang", language)
    screenshot(phone, f"feed-{kind}-{language}")


def test_german_pages(phone, live_server, episode):
    podcast = episode.podcast
    podcast.template_base_dir = "plain"
    podcast.description = "<p>Worum es geht.</p>"
    podcast.email = "podcast@example.org"
    podcast.save()
    phone.goto(live_server.url + podcast.get_url())
    expect(phone.get_by_role("heading", name="Beschreibung")).to_be_visible()
    expect(phone.get_by_role("button", name="Übernehmen")).to_be_visible()
    screenshot(phone, "plain")
    phone.set_viewport_size({"width": 393, "height": 1700})
    phone.goto(live_server.url + reverse("wagtailadmin_pages:edit", args=(podcast.pk,)))
    expect(phone.get_by_text("Diese Adresse ist öffentlich")).to_be_in_viewport()
    screenshot(phone, "podcast")
