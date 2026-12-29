"""Photos of phones are accepted, and the place they were taken at never reaches the storage."""

from io import BytesIO

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import translation
from PIL import ExifTags, Image, ImageChops, ImageFile, ImageStat
from PIL.PngImagePlugin import PngInfo
from wagtail.images import get_image_model

from cast import image_metadata
from cast.image_metadata import GPSInspectionBudgetExceeded, UploadRefused, has_location, sanitize_upload
from tests.phone_photos import (
    CITY_XMP,
    PLACE,
    POSITION_XMP,
    XMP_HEADER,
    exif,
    hdr_photo,
    jpeg,
    segment,
    xmp,
)


def clean(data, name="IMG_1.jpg"):
    return sanitize_upload(ContentFile(data, name=name)).read()


def assert_no_place(data):
    assert not has_location(ContentFile(data))
    for trace in (b"GPS", PLACE.encode(), b"+12.5000+034.2500", b"MPF\0", b"hdrgm", b"HDRGainMap"):
        assert trace not in data


def test_the_artificial_photo_is_what_phones_write():
    with Image.open(BytesIO(hdr_photo())) as photo:
        assert (photo.format, photo.n_frames, photo.size) == ("MPO", 2, (240, 160))
        photo.seek(1)
        assert (photo.size, photo.mode) == ((120, 80), "L")
    with Image.open(BytesIO(hdr_photo(ultra_hdr=True))) as photo:
        assert photo.format == "JPEG", "Pillow does not show the second picture of Ultra HDR"


@pytest.mark.parametrize(
    "photo",
    [
        {},
        {"place_xmp": CITY_XMP},
        {"gps": False, "place_xmp": POSITION_XMP},
        {"gps": False, "place_xmp": CITY_XMP},
        {"gps": False, "second_gps": True},
        {"gps": False, "second_xmp": POSITION_XMP},
        {"ultra_hdr": True},
        {"ultra_hdr": True, "gps": False, "second_gps": True},
        {"ultra_hdr": True, "gps": False, "second_xmp": POSITION_XMP},
        {"cut_off": True},
        {"gps": False, "tail": b"\0\0\0\x18ftypmp42" + b"\0\0\0\x1e\xa9xyz\0\x12\x15\xc7+12.5000+034.2500/"},
    ],
    ids=str,
)
def test_the_place_is_removed_from_photos_with_a_second_picture(photo):
    original = hdr_photo(**photo)

    result = clean(original)

    assert_no_place(result)
    with Image.open(BytesIO(original)) as before, Image.open(BytesIO(result)) as after:
        assert (after.format, getattr(after, "n_frames", 1), after.size) == ("JPEG", 1, before.size)
        assert after.info["icc_profile"] == before.info["icc_profile"]
        assert after.quantization == before.quantization
        assert after.getexif()[ExifTags.Base.Orientation] == 6
        assert after.getexif().get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.DateTimeOriginal] == "2026:12:01 10:00:00"
        assert max(ImageStat.Stat(ImageChops.difference(before.convert("RGB"), after)).rms) < 3


@pytest.mark.parametrize("ultra_hdr", [False, True])
def test_a_photo_without_a_place_keeps_every_byte(ultra_hdr):
    original = hdr_photo(gps=False, ultra_hdr=ultra_hdr)
    assert clean(original) == original


def test_a_place_in_the_second_part_of_long_xmp_is_removed():
    extended = b"http://ns.adobe.com/xmp/extension/\0" + b"0" * 40 + xmp(POSITION_XMP)
    assert_no_place(clean(jpeg((60, 40), segments=[segment(0xE1, extended)])))


@pytest.mark.parametrize("attributes", [POSITION_XMP, CITY_XMP])
@pytest.mark.parametrize("fmt", ["PNG", "WEBP", "AVIF", "HEIF"])
def test_a_place_in_xmp_is_removed_from_every_format(fmt, attributes):
    output = BytesIO()
    options = {"xmp": xmp(attributes)}
    if fmt == "PNG":
        info = PngInfo()
        info.add_itxt("XML:com.adobe.xmp", xmp(attributes).decode(), zip=True)
        options = {"pnginfo": info}
    Image.new("RGB", (64, 48), "teal").save(output, fmt, **options)

    result = clean(output.getvalue(), "photo")

    assert result != output.getvalue()
    assert_no_place(result)


@pytest.mark.parametrize(
    "attributes",
    [
        CITY_XMP.replace("photoshop:", "ps:").replace(":photoshop=", ":ps="),
        f'xmlns:e="http://iptc.org/std/Iptc4xmpExt/2008-02-29/" e:CountryName = "{PLACE}"',
        'xmlns:w="http://www.w3.org/2003/01/geo/wgs84_pos#" w:lat="12.5" w:long="34.25"',
    ],
)
def test_a_place_is_found_whatever_the_prefix_of_its_namespace(attributes):
    assert_no_place(clean(jpeg((60, 40), segments=[segment(0xE1, XMP_HEADER + xmp(attributes))])))


def test_a_place_in_an_element_without_a_prefix_is_found():
    packet = f'<rdf:li><City xmlns="http://ns.adobe.com/photoshop/1.0/">{PLACE}</City></rdf:li>'.encode()
    assert_no_place(clean(jpeg((60, 40), segments=[segment(0xE1, XMP_HEADER + packet)])))


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be"])
@pytest.mark.parametrize("attributes", [POSITION_XMP, CITY_XMP])
def test_a_place_in_utf_16_xmp_of_the_second_picture_is_removed(attributes, encoding):
    original = hdr_photo(gps=False, ultra_hdr=True)
    second = segment(0xE1, XMP_HEADER + xmp(attributes).decode().encode(encoding))
    at = original.rindex(b"\xff\xd8\xff") + 20
    assert_no_place(clean(original[:at] + second + original[at:]))


def test_xmp_without_a_place_keeps_every_byte():
    attributes = (
        'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" photoshop:DateCreated="2026-12-01" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:format="image/jpeg" dc:description="Capital: city of statues" '
        'xmlns:Iptc4xmpCore="http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/" Iptc4xmpCore:CiAdrCity="Studio"'
    )
    original = jpeg((60, 40), segments=[segment(0xE1, XMP_HEADER + xmp(attributes))])
    assert clean(original) == original


def test_xmp_in_utf_16_is_read(mocker):
    image = mocker.MagicMock(format="PNG", info={"xmp": xmp(POSITION_XMP).decode().encode("utf-16-le")})
    image.__enter__.return_value = image
    mocker.patch("cast.image_metadata.Image.open", return_value=image)
    mocker.patch("cast.image_metadata.has_gps", return_value=False)
    assert has_location(ContentFile(b""))


@pytest.mark.filterwarnings("ignore::UserWarning")
def test_a_place_in_damaged_exif_is_removed():
    data = exif(gps=True)
    start = data.index(b"\0\0") + 2 + 4  # Where the directory begins, behind "Exif" and the byte order.
    damaged = data[:start] + b"\x7f\x7f\x7f\x7f" + data[start + 4 :]
    original = jpeg((60, 40), segments=[segment(0xE1, damaged)])
    with Image.open(BytesIO(original)) as photo:
        assert image_metadata.GPS_INFO not in photo.getexif(), "Pillow does not show it"
    assert has_location(ContentFile(original))
    assert_no_place(clean(original))


@pytest.mark.parametrize("compress", [False, True])
@pytest.mark.parametrize("key", ["Raw profile type xmp", "Raw profile type APP1", "Raw profile type exif"])
def test_profiles_of_imagemagick_are_removed_from_png(key, compress):
    profile = exif(gps=True) if key.endswith("exif") else xmp(CITY_XMP)
    info = PngInfo()
    info.add_text(key, f"\n{key[17:]}\n{len(profile)}\n{profile.hex()}\n", zip=compress)
    output = BytesIO()
    Image.new("RGB", (8, 8), "teal").save(output, "PNG", pnginfo=info)

    result = clean(output.getvalue(), "a.png")

    assert b"TXt" not in result and b"tEXt" not in result
    assert_no_place(result)


def test_a_photo_whose_place_stays_is_refused():
    data = Image.Exif()
    data[ExifTags.Base.ImageDescription] = "photoshop:City Beispielstadt"
    with pytest.raises(UploadRefused, match="save it as JPEG"):
        clean(jpeg((60, 40), segments=[segment(0xE1, data.tobytes())]))


@pytest.mark.django_db
def test_every_way_to_upload_removes_the_place(admin_client, api_client, admin_user):
    admin_user.is_superuser = True
    admin_user.save()
    api_client.force_authenticate(user=admin_user)

    def upload():
        return SimpleUploadedFile("IMG_1.jpg", hdr_photo(place_xmp=CITY_XMP), content_type="image/jpeg")

    admin_client.post(reverse("wagtailimages:add"), {"title": "one", "file": upload()})
    admin_client.post(reverse("wagtailimages:add_multiple"), {"title": "many", "files[]": upload()})
    api_client.post(reverse("cast:api:editor_media_images"), {"title": "api", "file": upload()}, format="multipart")
    get_image_model().objects.create(title="direct", file=ContentFile(hdr_photo(), name="IMG_1.jpg"))

    images = get_image_model().objects.all()
    assert len(images) == 4
    for image in images:
        with image.file.open() as stored:
            assert_no_place(stored.read())


@pytest.mark.parametrize("size", [(8064, 6048), (8160, 6144), (9248, 6944), (16000, 3900)])
def test_large_photos_of_phones_fit(size):
    image_metadata.check_budget(1, size[0] * size[1])


def test_a_photo_with_50_megapixels_and_a_place_is_accepted():
    output = BytesIO()
    Image.new("L", (8160, 6144)).save(output, "JPEG", exif=exif(gps=True))
    assert_no_place(clean(output.getvalue()))


@pytest.mark.django_db
@pytest.mark.parametrize("bomb", [False, True])
def test_a_file_that_needs_too_much_memory_is_refused_before_it_is_decoded(mocker, monkeypatch, admin_user, bomb):
    admin_user.is_superuser = True
    output = BytesIO()
    Image.new("1", (10_000, 7_600)).save(output, "PNG")
    load = mocker.spy(ImageFile.ImageFile, "load")
    with pytest.raises(GPSInspectionBudgetExceeded, match="at most 75 megapixels"):
        clean(output.getvalue(), "large.png")
    if bomb:
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    form = image_form(admin_user, "large.png", output.getvalue())
    assert not form.is_valid()
    [error] = form.errors.as_data()["file"]
    assert (error.code, error.message) == (
        "file_too_many_pixels",
        "This image is too large; please scale it down to at most 75 megapixels and upload it again.",
    )
    load.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("limits", "code"),
    [({"max_upload_size": 1000}, "file_too_large"), ({"max_image_pixels": 500_000}, "file_too_many_pixels")],
)
def test_the_lower_limits_of_the_site_apply_before_a_heic_is_decoded(mocker, admin_user, limits, code):
    admin_user.is_superuser = True
    output = BytesIO()
    Image.effect_mandelbrot((1000, 800), (-2, -1.5, 1, 1.5), 20).convert("RGB").save(output, "HEIF")
    form = image_form(admin_user, "a.heic", output.getvalue())
    for attribute, value in limits.items():
        setattr(form.fields["file"], attribute, value)
    image_metadata.explain_refusals(form.fields["file"])
    load = mocker.spy(ImageFile.ImageFile, "load")
    opened = mocker.spy(Image, "open")

    assert [error.code for error in form.errors.as_data()["file"]] == [code]
    load.assert_not_called()
    assert opened.call_count == (0 if code == "file_too_large" else 1)


def png(size=(64, 48)):
    output = BytesIO()
    Image.new("RGB", size, "teal").save(output, "PNG")
    return output.getvalue()


def tiff():
    output = BytesIO()
    Image.new("RGB", (8, 8), "teal").save(output, "TIFF")
    return output.getvalue()


def animation_with_place():
    output = BytesIO()
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
    frames[0].save(output, "WEBP", save_all=True, append_images=frames[1:], exif=exif(gps=True))
    return output.getvalue()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "data", "limits", "code", "message"),
    [
        ("a.tif", tiff(), {}, "invalid_image_extension", "please save the image in one of these"),
        ("a.jpg", b"text", {}, "invalid_image", "please save it as JPEG and upload it again"),
        (
            "a.jpg",
            png(),
            {},
            "invalid_image_known_format",
            "This is a png image, but the name of the file ends differently; please",
        ),
        ("a.png", png(), {"max_upload_size": 100}, "file_too_large", "please scale the image down until"),
        ("a.png", png(), {"max_image_pixels": 100}, "file_too_many_pixels", "please scale it down to at most"),
        ("a.webp", animation_with_place(), {}, "gps_metadata", "please save it as JPEG and upload it again"),
        ("a.png", png()[:60], {}, "invalid_image", "please save it as JPEG and upload it again"),
    ],
)
def test_every_refusal_says_what_to_do(admin_user, name, data, limits, code, message):
    admin_user.is_superuser = True
    form = image_form(admin_user, name, data)
    for attribute, value in limits.items():
        setattr(form.fields["file"], attribute, value)
    image_metadata.explain_refusals(form.fields["file"])

    assert not form.is_valid()
    [error] = form.errors.as_data()["file"]
    assert message in " ".join(error.messages)
    assert error.code == code
    assert "%(" not in " ".join(error.messages)


def image_form(user, name, data):
    from wagtail.images.forms import get_image_form

    model = get_image_model()
    return get_image_form(model)(
        {"title": "a", "collection": "1"},
        {"file": SimpleUploadedFile(name, data)},
        instance=model(uploaded_by_user=user),
        user=user,
    )


@pytest.mark.django_db
def test_an_error_while_the_place_is_removed_is_a_refusal(admin_user, mocker):
    admin_user.is_superuser = True
    mocker.patch("cast.image_metadata.sanitize_upload", side_effect=OSError("broken"))
    form = image_form(admin_user, "a.png", png())
    assert not form.is_valid()
    [error] = form.errors.as_data()["file"]
    assert (error.code, error.message) == (
        "gps_metadata",
        "This file cannot be read as an image; please save it as JPEG and upload it again.",
    )


@pytest.mark.django_db
def test_refusals_are_translated(admin_user):
    admin_user.is_superuser = True
    with translation.override("de"):
        form = image_form(admin_user, "a.png", b"text")
        assert not form.is_valid()
        assert "bitte speichere sie als JPEG und lade sie noch einmal hoch." in str(form.errors)


@pytest.mark.django_db
def test_a_refusal_names_the_lower_limit_of_the_site(admin_user, settings):
    admin_user.is_superuser = True
    settings.WAGTAILIMAGES_MAX_IMAGE_PIXELS = 40_000_000
    output = BytesIO()
    Image.new("1", (10_000, 7_600)).save(output, "PNG")
    form = image_form(admin_user, "large.png", output.getvalue())
    assert "at most 40 megapixels" in str(form.errors)
