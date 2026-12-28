import io
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.http import Http404
from django.template import Context, Template
from django.test import RequestFactory, override_settings
from django.urls import include, path, reverse
from PIL import Image as PillowImage
from wagtail.images.models import SourceImageIOError

from cast import page_pictures
from cast.page_pictures import Poster, phone_picture, picture_address, place_pictures, poster_address, small_posters
from cast.views.page_pictures import poster as poster_view
from tests.urls import urlpatterns as test_urlpatterns

urlpatterns = [path("bilder/", include("cast.picture_urls")), *test_urlpatterns]
with_addresses = override_settings(ROOT_URLCONF=__name__)


def jpeg(size, exif=None) -> ContentFile:
    content = io.BytesIO()
    PillowImage.new("RGB", size, (200, 30, 30)).save(content, "JPEG", **({"exif": exif} if exif else {}))
    return ContentFile(content.getvalue(), name="photo.jpg")


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def video_with_poster(video):
    video.poster.save("photo.jpg", jpeg((3000, 2000)))
    yield video
    video.poster.delete(save=False)


def page(*blocks):
    return SimpleNamespace(body=[SimpleNamespace(value=[SimpleNamespace(block_type=t, value=v) for t, v in blocks])])


@pytest.mark.django_db
def test_addresses_are_those_of_the_storage_without_the_urls(image, video_with_poster):
    rendition = image.get_rendition("width-1|format-webp")
    assert picture_address(rendition) == rendition.url
    assert poster_address(video_with_poster) == video_with_poster.poster.url


@with_addresses
@pytest.mark.django_db
def test_picture_is_served_by_the_site_and_kept(client, image, monkeypatch):
    rendition = image.get_rendition("width-1|format-webp")
    address = picture_address(rendition)
    assert address.startswith(f"/bilder/picture/{image.pk}/")

    response = client.get(address)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/webp"
    assert response["Cache-Control"] == "public, max-age=604800"
    with rendition.file.open("rb") as file:
        assert response.content == file.read()

    monkeypatch.setattr("cast.views.page_pictures.get_image_model", None)  # not asked again
    assert client.get(address).content == response.content
    assert client.head(address).status_code == 200
    assert client.post(address).status_code == 405


@with_addresses
@pytest.mark.django_db
def test_only_addresses_from_a_page_are_served(client, image):
    rendition = image.get_rendition("width-1|format-webp")
    name = page_pictures.file_name(rendition.file)
    signature = page_pictures.signature("picture", image.pk, name)

    def status(kind, pk, signature, name):
        return client.get(reverse(f"cast_pictures:{kind}", args=[pk, signature, name])).status_code

    assert status("picture", image.pk, signature, name) == 200
    assert status("picture", image.pk, "guessed", name) == 404
    assert status("picture", image.pk + 1, signature, name) == 404
    assert status("poster", image.pk, signature, name) == 404
    # The signature is right, but there is no such file, or it is none to show from here.
    for other in ("gone.webp", "drawing.svg"):
        assert status("picture", image.pk, page_pictures.signature("picture", image.pk, other), other) == 404
    assert status("poster", 4711, page_pictures.signature("poster", 4711, "a.jpg"), "a.jpg") == 404


@with_addresses
@pytest.mark.django_db
def test_poster_becomes_small_and_upright(client, video):
    exif = PillowImage.Exif()
    exif[0x0112] = 6  # turned by a quarter
    video.poster.save("photo.jpg", jpeg((3000, 2000), exif))
    response = client.get(poster_address(video))
    assert response["Content-Type"] == "image/webp"
    [announced] = small_posters(page(("video", video.pk))).values()
    with PillowImage.open(io.BytesIO(response.content)) as small:
        assert small.size == (announced.width, announced.height)
        assert small.format == "WEBP"
        assert small.width < small.height <= 1280
        assert small.width <= 960
    video.poster.delete(save=False)


@with_addresses
@pytest.mark.django_db
def test_browser_goes_to_the_storage_if_the_file_cannot_be_read(client, video):
    video.poster.save("photo.jpg", ContentFile(b"no picture"))
    response = client.get(poster_address(video))
    assert response.status_code == 302
    assert response["Location"] == video.poster.url
    assert small_posters(page(("video", video.pk))) == {video.poster.url: Poster(poster_address(video))}
    video.poster.delete(save=False)


@pytest.mark.django_db
def test_replaced_poster_is_gone(video_with_poster):
    signature = page_pictures.signature("poster", video_with_poster.pk, "old.jpg")
    with pytest.raises(Http404):
        poster_view(RequestFactory().get("/"), video_with_poster.pk, signature, "old.jpg")


@with_addresses
@pytest.mark.django_db
def test_phone_picture_is_the_one_the_text_begins_with(image, monkeypatch):
    address = phone_picture(page(("heading", "Hi"), ("paragraph", "Text"), ("image", image.pk)))
    assert address.startswith("/bilder/picture/") and address.endswith(".webp")
    assert phone_picture(page(("image", image))) == address  # a preview holds objects
    assert phone_picture(page(("video", 1), ("image", image.pk))) == ""
    assert phone_picture(page(("image", None))) == ""
    assert phone_picture(page(("image", 4711))) == ""
    assert phone_picture(page(("paragraph", "Text"))) == ""

    def gone(self, spec):
        raise SourceImageIOError

    monkeypatch.setattr(type(image), "get_rendition", gone)
    assert phone_picture(page(("image", image.pk))) == ""
    image.file.name = "moving.GIF"
    assert phone_picture(page(("image", image))) == ""


@with_addresses
@pytest.mark.django_db
def test_post_with_an_image(post_with_image):
    assert phone_picture(post_with_image).startswith("/bilder/picture/")
    assert small_posters(post_with_image) == {}


@with_addresses
@pytest.mark.django_db
def test_post_with_a_video(post_with_video, video_with_poster, monkeypatch):
    posters = {video_with_poster.poster.url: Poster(poster_address(video_with_poster), 960, 640)}
    assert small_posters(post_with_video) == posters
    monkeypatch.setattr("cast.page_pictures.Image", None)  # the size is not read again
    assert small_posters(post_with_video) == posters
    assert phone_picture(post_with_video) == ""
    assert small_posters(page(("video", SimpleNamespace(poster=None)), ("video", None))) == {}


def test_place_pictures():
    html = (
        "<!-- <picture> --><script>'<img>'</script><audio><source src='a.mp3'></audio>"
        '<picture><source srcset="large.avif"><img src="large.jpg"></picture><picture><source srcset="b.avif"></picture>'
        '<video controls poster="https://cdn/a.jpg?x=1&amp;y=2" data-poster="a"></video><video poster="other.jpg"><video>'
    )
    posters = {"https://cdn/a.jpg?x=1&y=2": Poster("/p/a.webp", 960, 640)}
    placed = place_pictures(html, phone_picture="/small.webp?a&b", posters=posters)
    source = '<source media="(max-width: 480px)" srcset="/small.webp?a&amp;b" type="image/webp">'
    assert placed == html.replace('<source srcset="large', f'{source}<source srcset="large').replace(
        'poster="https://cdn/a.jpg?x=1&amp;y=2"', 'poster="/p/a.webp" width="960" height="640"'
    )
    assert place_pictures(html) == html
    alone = '<img src="a.jpg"><picture><source srcset="b.avif"></picture>'
    assert place_pictures(alone, phone_picture="/small.webp") == alone


def test_a_video_keeps_its_own_size():
    html = '<video width="10" poster="a.jpg">'
    assert place_pictures(html, posters={"a.jpg": Poster("b.webp", 2, 1)}) == '<video width="10" poster="b.webp">'
    assert place_pictures('<video poster="a.jpg">', posters={"a.jpg": Poster("b.webp")}) == '<video poster="b.webp">'


@with_addresses
@pytest.mark.django_db
def test_template_tags(image, post_with_image):
    template = Template(
        "{% load cast_page_pictures %}{% cast_page_pictures page True as pictures %}{% cast_page_pictures page as rest %}"
        '{% filter cast_place_pictures:pictures %}<picture><source srcset="a"></picture>{% endfilter %}|'
        '{% filter cast_place_pictures:rest %}<source srcset="b">{% endfilter %}|{{ cover|cast_picture_address }}'
    )
    cover = image.get_rendition("width-1|format-webp")
    html = template.render(Context({"page": post_with_image, "cover": cover}))
    assert f'srcset="{phone_picture(post_with_image)}"' in html
    assert html.endswith(f'|<source srcset="b">|{picture_address(cover)}')
