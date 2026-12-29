"""Opt-in: CAST_RUN_BROWSER=1 uv run pytest tests/photos_browser_test.py -v.

Post 25 artificial photos from a phone and from a computer. CAST_BROWSER_SCREENSHOTS names a folder for pictures.
"""

import os
import random
from io import BytesIO
from pathlib import Path

import pytest
from django.urls import reverse
from PIL import ExifTags, Image as PillowImage, ImageDraw
from wagtail.images.models import Image

from cast.models import Post
from cast.views.photos import PhotoUploadView
from tests.photos_test import logged_in, writer

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
expect = playwright_api.expect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.environ.get("CAST_RUN_BROWSER") != "1", reason="Opt-in real browser journey"),
]
PHONE = {"viewport": {"width": 393, "height": 740}, "has_touch": True, "device_scale_factor": 2}
COMPUTER = {"viewport": {"width": 1280, "height": 800}}


def photo(number):
    """A hill at another time of the day. The name says nothing about the order."""
    image = PillowImage.new("RGB", (1200, 900), (250 - number * 7, 180 - number * 3, 90 + number * 6))
    draw = ImageDraw.Draw(image)
    draw.ellipse((100 + number * 35, 120, 260 + number * 35, 280), fill=(255, 240, 180))
    draw.ellipse((-300, 500, 900, 1500), fill=(40, 110 - number * 2, 70))
    draw.ellipse((500, 600, 1700, 1500), fill=(30, 85 - number, 60))
    exif = PillowImage.Exif()
    exif[ExifTags.IFD.Exif] = {ExifTags.Base.DateTimeOriginal: f"2026:12:01 10:{number:02}:00"}
    output = BytesIO()
    image.save(output, "JPEG", exif=exif.tobytes())
    return {"name": f"IMG_{9000 - number * 37}.jpg", "mimeType": "image/jpeg", "buffer": output.getvalue()}


@pytest.fixture(scope="module")
def photos():
    result = [photo(number) for number in range(25)]
    random.Random(1).shuffle(result)
    return result


@pytest.fixture(params=["add_page publish_page"])
def cms(pg_editor_actors, request, settings, monkeypatch, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    settings.LANGUAGE_CODE = "de"
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.db"
    settings.CAST_IMAGE_FORMATS = ["jpeg"]
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    return logged_in(writer(*request.param.split()))


@pytest.fixture(params=["chromium", "webkit"])
def browser(request, cms):  # the database first: Django refuses it once Playwright runs
    with playwright_api.sync_playwright() as playwright:
        browser_type = getattr(playwright, request.param)
        if not Path(browser_type.executable_path).exists():
            pytest.skip(f"uv run playwright install {request.param}")
        browser = browser_type.launch()
        try:
            yield browser
        finally:
            browser.close()


def open_page(browser, cms, live_server, settings, device, path=None, **options):
    context = browser.new_context(**device, locale="de-DE", **options)
    session = cms.cookies[settings.SESSION_COOKIE_NAME].value
    context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": session, "url": live_server.url}])
    page = context.new_page()
    page.set_default_timeout(15000)
    page.browser_errors = []
    # The pages of the blog have scripts of their own.
    page.on("pageerror", lambda e: "ViewTransition" in str(e) or page.browser_errors.append(str(e)))
    page.goto(live_server.url + (path or reverse("cast-photos:index")))
    return page


@pytest.fixture(params=[PHONE, COMPUTER], ids=["phone", "computer"])
def page(request, browser, cms, live_server, settings):
    page = open_page(browser, cms, live_server, settings, request.param)
    yield page
    assert page.browser_errors == []
    page.context.close()


def screenshot(page, name, whole=False):
    if folder := os.environ.get("CAST_BROWSER_SCREENSHOTS"):
        size = page.viewport_size
        if whole:  # Not the window, but an area in it scrolls.
            height = page.evaluate("document.querySelector('#main').scrollHeight")
            page.set_viewport_size({"width": size["width"], "height": height})
        page.wait_for_timeout(400)
        browser = page.context.browser.browser_type.name
        page.screenshot(path=f"{folder}/{browser}-{size['width']}-{name}.png")
        page.set_viewport_size(size)


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def tiles(page, state):
    return page.locator(f'.cast-photos__tile[data-state="{state}"]')


def gallery(post):
    """The titles of the photos in the stored gallery, in their order."""
    [section] = post.body.raw_data
    ids = [
        item.get("value", item)["image"]
        for block in section["value"]
        if block["type"] == "gallery"
        for item in block["value"]["gallery"]
    ]
    titles = dict(Image.objects.values_list("pk", "title"))
    return [titles[pk] for pk in ids]


def by_time(photos):
    return sorted((photo["name"][:-4] for photo in photos), reverse=True)


def test_25_photos_become_a_post(page, photos):
    screenshot(page, "1-leer")
    page.locator("#cast-photos-input").set_input_files(photos)
    page.get_by_label("Titel").fill("Heute")
    page.get_by_label("Text").fill("Ein Tag am Hügel.\nMorgen gehen wir wieder hin.")
    screenshot(page, "2-laedt-hoch")
    # Do not wait for the photos.
    button(page, "Veröffentlichen").click()
    screenshot(page, "3-wartet")
    screenshot(page, "3-wartet-ganz", whole=True)
    expect(page.get_by_role("heading", name="Dein Beitrag ist veröffentlicht")).to_be_visible(timeout=60000)
    screenshot(page, "4-fertig")

    post = Post.objects.get()
    assert post.live and post.title == "Heute"
    assert gallery(post) == by_time(photos)
    assert Image.objects.count() == 25
    page.get_by_role("link", name="Beitrag ansehen").click()
    expect(page.locator("a picture")).to_have_count(25)
    page.go_back()
    page.go_back()
    # An empty page, not the photos of the finished post.
    expect(page.locator(".cast-photos__tile")).to_have_count(0)


def test_a_lost_connection_and_a_refused_photo(page, photos, monkeypatch):
    stored = []
    answer = PhotoUploadView._created

    def answer_later(self, image, user):
        if image.title == photos[4]["name"][:-4]:
            stored.append(image.pk)
            if len(stored) == 1:
                raise ConnectionError("The server stores the photo, but the answer gets lost.")
        return answer(self, image, user)

    monkeypatch.setattr(PhotoUploadView, "_created", answer_later)

    def interrupt(route):
        body = route.request.post_data_buffer or b""
        if photos[3]["name"].encode() in body:
            route.abort()
        else:
            route.continue_()

    page.route("**/photos/upload/", interrupt)
    page.evaluate("() => { window.setTimeout = (original => (call, wait) => original(call, wait / 20))(setTimeout) }")
    broken = {"name": "Notiz.jpg", "mimeType": "image/jpeg", "buffer": b"no photo"}
    page.locator("#cast-photos-input").set_input_files([*photos[:12], broken])

    expect(tiles(page, "done")).to_have_count(11, timeout=30000)
    expect(tiles(page, "failed")).to_have_count(2)
    problems = page.locator("[data-photos-problems]")
    expect(problems).to_contain_text("Die Verbindung wurde unterbrochen.")
    expect(problems).to_contain_text("Notiz.jpg Diese Datei lässt sich nicht als Bild lesen")
    expect(button(page, "Ohne 2 Fotos veröffentlichen")).to_be_visible()
    problems.scroll_into_view_if_needed()
    screenshot(page, "5-probleme")
    screenshot(page, "5-probleme-ganz", whole=True)
    assert len(stored) == 2 and stored[0] == stored[1]
    assert Image.objects.count() == 11, "the photo with the lost answer is stored once"

    page.unroute("**/photos/upload/", interrupt)
    button(page, "Erneut versuchen").click()
    expect(tiles(page, "done")).to_have_count(12, timeout=30000)
    button(page, "Notiz.jpg entfernen").click()
    expect(problems).to_be_hidden()

    # The post is created, but the answer gets lost. Trying again must not create a second one.
    lost = []

    def lose_answer(route):
        lost.append(route.fetch().status)
        route.abort()

    page.route("**/photos/post/", lose_answer, times=1)
    button(page, "Als Entwurf speichern").click()
    expect(page.locator("[data-photos-notice]")).to_contain_text("Der Beitrag wird nicht doppelt angelegt")
    screenshot(page, "6-keine-antwort")
    button(page, "Als Entwurf speichern").click()
    expect(page.get_by_role("heading", name="Dein Entwurf ist gespeichert")).to_be_visible(timeout=30000)
    screenshot(page, "7-entwurf")
    assert lost == [201]
    assert Image.objects.count() == 12
    assert not Post.objects.get().live


def test_removing_photos_with_the_keyboard(page, photos):
    page.locator("#cast-photos-input").set_input_files(photos[:3])
    expect(tiles(page, "done")).to_have_count(3, timeout=30000)
    # The buttons are always there, and never on top of the field with the focus.
    expect(button(page, "Veröffentlichen")).to_be_in_viewport(ratio=1)
    page.locator("#cast-photos-text").focus()
    page.wait_for_timeout(500)
    text = page.locator("#cast-photos-text").bounding_box()
    assert text["y"] + text["height"] <= page.locator(".cast-photos__bar").bounding_box()["y"]
    names = [name + ".jpg" for name in by_time(photos[:3])]
    button(page, f"{names[1]} entfernen").focus()
    page.keyboard.press("Enter")
    expect(button(page, f"{names[2]} entfernen")).to_be_focused()
    expect(page.locator(".cast-photos__tile")).to_have_count(2)
    # The same photos again: only the removed one is new.
    page.locator("#cast-photos-input").set_input_files(photos[:3])
    expect(tiles(page, "done")).to_have_count(3, timeout=30000)
    expect(page.locator("[data-photos-live]")).to_contain_text("3 Fotos hochgeladen")
    assert page.locator(".cast-photos__name").all_text_contents() == names
    page.wait_for_timeout(300)
    assert Image.objects.count() == 3


@pytest.mark.parametrize("cms", ["add_page"], indirect=True)
def test_a_person_who_may_not_publish(page, photos):
    page.locator("#cast-photos-input").set_input_files(photos[:2])
    expect(button(page, "Veröffentlichen")).to_be_hidden()
    expect(page.get_by_text("Du kannst in diesem Blog Entwürfe speichern")).to_be_visible()
    screenshot(page, "8-ohne-recht")
    button(page, "Als Entwurf speichern").click()
    expect(page.get_by_role("heading", name="Dein Entwurf ist gespeichert")).to_be_visible(timeout=30000)
    screenshot(page, "9-entwurf-ohne-recht")
    assert not Post.objects.get().live


def test_after_a_logout_nothing_is_lost(page, photos, cms, live_server, settings):
    session = page.context.cookies()
    page.context.clear_cookies()
    page.locator("#cast-photos-input").set_input_files(photos[:2])
    expect(page.locator("[data-photos-problems]")).to_contain_text("Du wurdest abgemeldet")
    expect(page.get_by_role("link", name="In einem neuen Tab anmelden")).to_be_visible()
    screenshot(page, "10-abgemeldet")
    page.context.add_cookies(session)
    button(page, "Erneut versuchen").click()
    expect(tiles(page, "done")).to_have_count(2, timeout=30000)


@pytest.mark.parametrize("options", [{"color_scheme": "dark"}], ids=["dark"])
def test_dark_and_large(browser, cms, live_server, settings, photos, options):
    page = open_page(browser, cms, live_server, settings, PHONE, **options)
    page.locator("#cast-photos-input").set_input_files(photos[:7])
    expect(tiles(page, "done")).to_have_count(7, timeout=30000)
    screenshot(page, "11-dunkel")
    page.add_style_tag(content="html { font-size: 200% }")
    screenshot(page, "12-grosse-schrift", whole=True)
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0
    page.context.close()


@pytest.mark.parametrize("cms", ["add_page change_page publish_page"], indirect=True)
def test_several_photos_into_a_gallery_of_the_page_editor(browser, cms, live_server, settings, photos, post):
    post.body = [
        {
            "type": "overview",
            "value": [
                {"type": "gallery", "value": {"layout": "default", "gallery": [{"image": None, "caption": ""}]}}
            ],
        }
    ]
    post.save()
    post.save_revision()
    path = reverse("wagtailadmin_pages:edit", args=[post.pk])
    page = open_page(browser, cms, live_server, settings, PHONE, path)
    page.locator(".cast-gallery-upload input").set_input_files(photos[:8])
    expect(page.locator(".cast-gallery-upload [role=status]")).to_have_text(
        "8 Fotos zur Galerie hinzugefügt", timeout=30000
    )
    button(page, "Mehrere Fotos hinzufügen").scroll_into_view_if_needed()
    screenshot(page, "13-galerie-im-editor")
    page.evaluate("document.querySelector('#page-edit-form').requestSubmit()")
    expect(page.locator(".messages .success")).to_be_visible(timeout=30000)
    page.wait_for_load_state("networkidle")
    draft = Post.objects.get(pk=post.pk).get_latest_revision_as_object()
    assert gallery(draft) == by_time(photos[:8])
    assert page.browser_errors == []
    page.context.close()
