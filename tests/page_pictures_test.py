import io
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.http import Http404
from django.template import Context, Template
from django.test import RequestFactory, override_settings
from django.urls import include, path, reverse
from PIL import Image as PillowImage, ImageCms

from cast import page_pictures
from cast.models import Video
from cast.page_pictures import Poster, phone_picture, picture_address, place_pictures, poster_address, small_posters
from cast.views.page_pictures import poster as poster_view
from tests.urls import urlpatterns as test_urlpatterns

urlpatterns = [path("bilder/", include("cast.picture_urls")), *test_urlpatterns]
with_addresses = override_settings(ROOT_URLCONF=__name__)


def jpeg(size, mode="RGB", **options) -> ContentFile:
    content = io.BytesIO()
    PillowImage.new(mode, size).save(content, "JPEG", **options)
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
    video.poster.save("photo.jpg", jpeg((3000, 2000), exif=exif))
    response = client.get(poster_address(video))
    assert response["Content-Type"] == "image/webp"
    [announced] = small_posters(page(("video", video.pk))).values()
    with PillowImage.open(io.BytesIO(response.content)) as small:
        assert (announced.width, announced.height) == (2000, 3000)
        assert small.width / small.height == pytest.approx(2 / 3, abs=0.01)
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
def test_phone_picture_is_the_one_the_text_begins_with(image):
    address = phone_picture(page(("heading", "Hi"), ("paragraph", "Text"), ("image", image.pk)))
    assert address.startswith("/bilder/picture/") and address.endswith(".webp")
    assert phone_picture(page(("image", image))) == address  # a preview holds objects
    assert phone_picture(page(("video", 1), ("image", image.pk))) == ""
    assert phone_picture(page(("image", None))) == ""
    assert phone_picture(page(("image", 4711))) == ""
    assert phone_picture(page(("paragraph", "Text"))) == ""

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
    posters = {video_with_poster.poster.url: Poster(poster_address(video_with_poster), 3000, 2000)}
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
    posters = {"https://cdn/a.jpg": Poster("/p/a.webp", 960, 640)}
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
def test_a_broken_picture_does_not_break_the_page(image, monkeypatch, caplog):
    calls = []

    def broken(self, spec):
        calls.append(spec)
        raise OSError("image file is truncated")

    monkeypatch.setattr(type(image), "get_rendition", broken)
    assert phone_picture(page(("image", image.pk))) == phone_picture(page(("image", image.pk))) == ""
    assert len(calls) == 1  # not tried again on every view
    assert f"image {image.pk}" in caplog.text


@pytest.mark.django_db
def test_nothing_changes_without_the_urls(video_with_poster, monkeypatch):
    monkeypatch.setattr("cast.page_pictures.Image", None)  # the storage is not read
    assert small_posters(page(("video", video_with_poster.pk))) == {}


@with_addresses
@pytest.mark.django_db
def test_a_silent_storage_is_asked_once_for_a_page(user, monkeypatch):
    videos = [
        SimpleNamespace(pk=pk, poster=SimpleNamespace(url=f"/{pk}.jpg?sig={pk}", name=f"{pk}.jpg")) for pk in (1, 2)
    ]
    asked = []

    def no_answer(video):
        asked.append(video.pk)
        return ()

    monkeypatch.setattr("cast.page_pictures._poster_size", no_answer)
    posters = small_posters(page(*(("video", video) for video in videos)))
    assert posters == {f"/{video.pk}.jpg": Poster(poster_address(video)) for video in videos}
    assert asked == [1]
    # The storage signs the address anew when the block is rendered.
    assert 'poster="/bilder/poster/1/' in place_pictures('<video poster="/1.jpg?sig=other">', posters=posters)


@with_addresses
@pytest.mark.django_db
@pytest.mark.parametrize("damage", ["unreadable", "missing"])
def test_a_broken_poster_leaves_the_size_of_the_others(user, damage):
    videos = [Video.objects.create(user=user, title=title) for title in ("broken", "good")]
    videos[0].poster.save("broken.jpg", ContentFile(b"not a picture"))
    videos[1].poster.save("good.jpg", jpeg((300, 200)))
    if damage == "missing":
        videos[0].poster.storage.delete(videos[0].poster.name)

    blocks = page(*(("video", video.pk) for video in videos))
    for _ in range(2):  # the second time from the cache
        assert [poster[1:] for poster in small_posters(blocks).values()] == [(0, 0), (300, 200)]


@with_addresses
@pytest.mark.django_db
def test_a_storage_that_fails_while_reading_is_not_asked_again(user, monkeypatch):
    videos = [Video.objects.create(user=user, title=title) for title in ("first", "second")]
    asked = []

    class Silent(io.BytesIO):
        def read(self, *args):
            raise TimeoutError

    for video in videos:
        video.poster.save("photo.jpg", jpeg((300, 200)))

    def open_poster(name, mode="rb"):
        asked.append(name)
        return Silent()

    monkeypatch.setattr(videos[0].poster.storage, "open", open_poster)
    blocks = page(*(("video", video.pk) for video in videos))
    for _ in range(2):
        assert [poster[1:] for poster in small_posters(blocks).values()] == [(0, 0), (0, 0)]
    assert asked == [videos[0].poster.name]


@with_addresses
@pytest.mark.django_db
def test_formats_that_are_not_served_keep_their_address(image):
    rendition = SimpleNamespace(image_id=1, file=SimpleNamespace(name="images/a.width-20.gif"), url="/media/a.gif")
    assert picture_address(rendition) == "/media/a.gif"


@with_addresses
@pytest.mark.django_db
@pytest.mark.parametrize(("mode", "kept"), [("RGB", True), ("L", False)])
def test_colors_of_a_poster_keep_their_profile(client, video, mode, kept):
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    video.poster.save("photo.jpg", jpeg((20, 10), mode=mode, icc_profile=profile))
    with PillowImage.open(io.BytesIO(client.get(poster_address(video)).content)) as small:
        assert (small.info.get("icc_profile") == profile) == kept
    video.poster.delete(save=False)


@pytest.mark.django_db
def test_addresses_survive_a_new_secret_key(settings):
    settings.SECRET_KEY = "old"
    signature = page_pictures.signature("picture", 1, "a.webp")
    settings.SECRET_KEY = "new"
    assert not page_pictures.signature_is_valid("picture", 1, "a.webp", signature)
    settings.SECRET_KEY_FALLBACKS = ["old"]
    assert page_pictures.signature_is_valid("picture", 1, "a.webp", signature)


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
