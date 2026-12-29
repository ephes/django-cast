"""Opt-in: CAST_RUN_BROWSER=1 uv run pytest tests/photos_browser_test.py -v.

Post 25 artificial photos from a phone and from a computer. CAST_BROWSER_SCREENSHOTS names a folder for pictures.
"""

import os
import random
from io import BytesIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from PIL import ExifTags, Image as PillowImage, ImageDraw
from wagtail.images.models import Image

from cast.models import Post
from cast.views.photos import PhotoUploadView
from tests.photos_test import logged_in, writer

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
expect = playwright_api.expect
User = get_user_model()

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
    page.on("pageerror", lambda e: "Transition" in str(e) or page.browser_errors.append(str(e)))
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


def hold_uploads(page):
    """No photo arrives from now on until somebody calls the function that this returns."""
    held, is_open = [], []
    page.route("**/photos/upload/", lambda route: route.continue_() if is_open else held.append(route))

    def release():
        is_open.append(True)
        for route in held:
            route.continue_()

    return release


def notice(page):
    return page.locator("[data-photos-notice]")


def log_in(page, live_server, user):
    """Somebody logs in in another tab, in place of whoever was there."""
    user.set_password("secret")
    user.save()
    tab = page.context.new_page()
    page.context.clear_cookies(name="sessionid")
    tab.goto(live_server.url + reverse("wagtailadmin_login"))
    tab.locator("[name=username]").fill(user.username)
    tab.locator("[name=password]").fill("secret")
    tab.locator("[name=password]").press("Enter")
    tab.wait_for_url(live_server.url + reverse("wagtailadmin_home"))
    tab.close()


def lose_answers(page, times):
    page.route("**/photos/post/", lambda route: (route.fetch(), route.abort()), times=times)


def by_time(photos):
    return sorted((photo["name"][:-4] for photo in photos), reverse=True)


def test_25_photos_become_a_post(page, photos):
    screenshot(page, "1-leer")
    release = hold_uploads(page)
    page.locator("#cast-photos-input").set_input_files(photos)
    page.get_by_label("Titel").fill("Heute")
    page.get_by_label("Text").fill("Ein Tag am Hügel.\nMorgen gehen wir wieder hin.")
    screenshot(page, "2-laedt-hoch")
    # Do not wait for the photos.
    button(page, "Veröffentlichen").click()
    screenshot(page, "3-wartet")
    screenshot(page, "3-wartet-ganz", whole=True)
    # In a tunnel. The post goes on by itself afterwards, because nobody has changed it.
    page.context.set_offline(True)
    release()
    expect(page.locator("[data-photos-notice]")).to_contain_text("deshalb ist noch nichts gespeichert")
    screenshot(page, "3-netz-weg")
    assert not Post.objects.exists()
    page.context.set_offline(False)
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


@pytest.fixture
def phone(browser, cms, live_server, settings):
    page = open_page(browser, cms, live_server, settings, PHONE)
    yield page
    assert page.browser_errors == []
    page.context.close()


def test_what_was_taken_offline_is_not_published_again(phone, photos):
    phone.locator("#cast-photos-input").set_input_files(photos[:2])
    expect(tiles(phone, "done")).to_have_count(2, timeout=30000)
    lose_answers(phone, 1)
    button(phone, "Veröffentlichen").click()
    expect(notice(phone)).to_contain_text("Der Beitrag wird nicht doppelt angelegt")
    post = Post.objects.get()
    assert post.live
    post.unpublish()
    post.title = "Noch nicht für alle"
    post.save_revision()

    button(phone, "Veröffentlichen").click()

    expect(phone.get_by_role("heading", name="Dein Beitrag ist nicht öffentlich")).to_be_visible(timeout=30000)
    expect(phone.get_by_role("link", name="Beitrag bearbeiten")).to_be_visible()
    screenshot(phone, "14-nicht-oeffentlich")
    assert not Post.objects.get().live


def test_another_account_cannot_go_on_with_it(phone, photos, cms, live_server):
    first, second = (User.objects.get(pk=pk) for pk in (cms.session["_auth_user_id"], writer("add_page").pk))
    for user in (first, second):
        user.groups.set([*first.groups.all()])
    phone.locator("#cast-photos-input").set_input_files(photos[:2])
    phone.get_by_label("Text").fill("Ein Tag am Hügel.")
    expect(tiles(phone, "done")).to_have_count(2, timeout=30000)
    lose_answers(phone, 1)
    button(phone, "Veröffentlichen").click()
    expect(notice(phone)).to_contain_text("Der Beitrag wird nicht doppelt angelegt")

    log_in(phone, live_server, second)
    button(phone, "Veröffentlichen").click()
    expect(notice(phone)).to_contain_text("Jetzt ist ein anderes Konto angemeldet")
    screenshot(phone, "15-anderes-konto")
    assert Post.objects.count() == 1
    expect(phone.get_by_label("Text")).to_have_value("Ein Tag am Hügel.")
    # The other account does not see it, not even in the same tab.
    phone.evaluate("window.addEventListener('beforeunload', event => event.stopImmediatePropagation(), true)")
    phone.reload()
    expect(phone.get_by_label("Text")).to_have_value("")

    log_in(phone, live_server, first)
    phone.reload()
    expect(phone.get_by_label("Text")).to_have_value("Ein Tag am Hügel.")
    button(phone, "Veröffentlichen").click()
    expect(phone.get_by_role("heading", name="Dein Beitrag ist veröffentlicht")).to_be_visible(timeout=30000)
    assert Post.objects.get().owner == first


def test_only_what_was_confirmed_is_published(phone, photos):
    release = hold_uploads(phone)
    phone.locator("#cast-photos-input").set_input_files(photos[:4])
    phone.get_by_label("Text").fill("Ein Tag am Hügel.")
    button(phone, "Veröffentlichen").click()
    expect(phone.get_by_label("Text")).not_to_be_editable()
    expect(phone.locator("#cast-photos-input")).to_be_disabled()
    phone.get_by_label("Text").scroll_into_view_if_needed()
    screenshot(phone, "16-bestaetigt-und-gesperrt")
    button(phone, "Noch etwas ändern").click()
    phone.get_by_label("Text").fill("Ein Tag am Hügel. Und mor")
    release()
    expect(tiles(phone, "done")).to_have_count(4, timeout=30000)
    phone.wait_for_timeout(500)
    assert not Post.objects.exists()
    phone.get_by_label("Text").fill("Ein Tag am Hügel. Und morgen wieder.")
    button(phone, "Veröffentlichen").click()
    expect(phone.get_by_role("heading", name="Dein Beitrag ist veröffentlicht")).to_be_visible(timeout=30000)
    assert "Und morgen wieder." in str(Post.objects.get().body.raw_data[0])


def test_no_answer_at_all_and_a_page_that_is_loaded_again(phone, photos):
    phone.evaluate("() => { window.setTimeout = (original => (call, wait) => original(call, wait / 20))(setTimeout) }")
    phone.on("dialog", lambda dialog: dialog.accept())
    held = []

    def hold(route):
        body = route.request.post_data_buffer or b""
        held.append(route) if photos[1]["name"].encode() in body else route.continue_()

    phone.route("**/photos/upload/", hold)
    phone.locator("#cast-photos-input").set_input_files(photos[:4])
    phone.get_by_label("Titel").fill("Heute")
    phone.get_by_label("Text").fill("Ein Tag am Hügel.")
    expect(tiles(phone, "done")).to_have_count(3, timeout=30000)
    phone.reload()
    expect(phone.get_by_text("Die Seite wurde neu geladen")).to_be_visible()
    expect(phone.locator("[data-photos-reasons]")).to_contain_text(photos[1]["name"])
    expect(phone.locator(".cast-photos__tile canvas:visible")).to_have_count(4)
    screenshot(phone, "17-neu-geladen")
    screenshot(phone, "17-neu-geladen-ganz", whole=True)
    phone.unroute("**/photos/upload/")
    phone.locator("#cast-photos-input").set_input_files(photos[:4])
    expect(tiles(phone, "done")).to_have_count(4, timeout=30000)
    assert Image.objects.count() == 4

    phone.evaluate("() => { window.setTimeout = (original => (call, wait) => original(call, wait / 20))(setTimeout) }")
    phone.route("**/photos/post/", lambda route: held.append(route), times=1)
    button(phone, "Veröffentlichen").click()
    expect(phone.get_by_text("Einen Moment, der Beitrag wird gespeichert")).to_be_visible()
    expect(notice(phone)).to_contain_text("Der Beitrag wird nicht doppelt angelegt")
    assert not Post.objects.exists()
    # The server gets the second attempt, and only its answer is lost. Then the phone loads the page again.
    lose_answers(phone, 1)
    button(phone, "Veröffentlichen").click()
    expect(notice(phone)).to_be_hidden()
    expect(notice(phone)).to_contain_text("Der Beitrag wird nicht doppelt angelegt")
    phone.reload()
    expect(phone.get_by_label("Text")).to_have_value("Ein Tag am Hügel.")
    expect(phone.get_by_label("Text")).not_to_be_editable()
    screenshot(phone, "18-neu-geladen-ohne-antwort")
    button(phone, "Veröffentlichen").click()
    expect(phone.get_by_role("heading", name="Dein Beitrag ist veröffentlicht")).to_be_visible(timeout=30000)
    assert gallery(Post.objects.get()) == by_time(photos[:4])
    phone.get_by_role("link", name="Weitere Fotos posten").click()
    expect(phone.get_by_label("Text")).to_have_value("")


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


@pytest.mark.parametrize("cms", ["add_page change_page publish_page"], indirect=True)
def test_a_gallery_keeps_the_order_and_says_what_saving_would_lose(browser, cms, live_server, settings, photos, post):
    post.body = [
        {"type": "overview", "value": [{"type": "gallery", "value": {"layout": "default", "gallery": []}}]},
    ]
    post.save()
    post.save_revision()
    path = reverse("wagtailadmin_pages:edit", args=[post.pk])
    page = open_page(browser, cms, live_server, settings, PHONE, path)
    page.evaluate("() => { window.setTimeout = (original => (call, wait) => original(call, wait / 20))(setTimeout) }")
    chosen = sorted(photos[:5], key=lambda photo: photo["name"], reverse=True)

    def interrupt(route):
        body = route.request.post_data_buffer or b""
        route.abort() if chosen[1]["name"].encode() in body else route.continue_()

    page.route("**/photos/upload/", interrupt)
    page.locator(".cast-gallery-upload input").set_input_files(chosen)
    expect(button(page, "Ohne 1 Foto hinzufügen")).to_be_visible(timeout=30000)
    button(page, "Ohne 1 Foto hinzufügen").scroll_into_view_if_needed()
    screenshot(page, "19-galerie-wartet")

    said = []
    page.once("dialog", lambda dialog: (said.append(dialog.message), dialog.dismiss()))
    save = page.locator("button.action-save:visible").first
    save.click()
    assert said == ["5 Fotos sind noch nicht in der Galerie. Willst du ohne sie speichern?"]
    expect(save).to_be_enabled()
    page.unroute("**/photos/upload/", interrupt)
    button(page, "Erneut versuchen").click()
    expect(page.locator(".cast-gallery-upload [role=status]")).to_have_text(
        "5 Fotos zur Galerie hinzugefügt", timeout=30000
    )
    page.wait_for_timeout(1000)
    save.click()
    expect(page.locator(".messages .success")).to_be_visible(timeout=30000)
    draft = Post.objects.get(pk=post.pk).get_latest_revision_as_object()
    assert gallery(draft) == by_time(chosen)
    assert page.browser_errors == []
    page.context.close()
