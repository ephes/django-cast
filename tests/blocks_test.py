import json
import re
from types import SimpleNamespace
from typing import cast
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from django.core.exceptions import ValidationError
from django.core.files.storage import Storage
from django.template import Context, Template
from django.template.loader import get_template
from wagtail.images.blocks import ImageChooserBlock
from wagtail.images.models import AbstractImage, AbstractRendition, Image

import cast.renditions as renditions
from cast.blocks import (
    AudioChooserBlock,
    CastImageChooserBlock,
    CodeBlock,
    EmptyImageRepository,
    GalleryBlock,
    GalleryBlockWithLayout,
    GalleryImageChooserBlock,
    VideoChooserBlock,
    get_srcset_images_for_slots,
    prepare_context_for_gallery,
)
from cast.models import Audio, Gallery, Video
from cast.renditions import IMAGE_TYPE_TO_SLOTS, Height, Width
from tests.factories import PostFactory


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, ""),  # make sure None is rendered as empty string
        (  # make sure source is rendered even if language is not found
            {"language": "nonexistent", "source": "blub"},
            '<div class="highlight"><pre><span></span>blub\n</pre></div>\n',
        ),
        (  # happy path
            {
                "language": "python",
                "source": "print('hello world!')",
            },
            (
                '<div class="highlight"><pre><span></span><span class="nb">print'
                '</span><span class="p">(</span><span class="s1">&#39;hello world!&#39;'
                '</span><span class="p">)</span>\n'
                "</pre></div>\n"
            ),
        ),
    ],
)
def test_code_block_value(value, expected):
    block = CodeBlock()
    rendered = block.render_basic(value)
    # Pygments 2.21 stopped escaping single quotes; normalize both sides so the
    # test passes with older and newer Pygments versions.
    assert rendered.replace("&#39;", "'") == expected.replace("&#39;", "'")


@pytest.mark.parametrize(
    "context",
    [
        None,  # context is None
        {},  # template_base_dir not in context
        {"template_base_dir": "nonexistent"},  # template_base_dir does not exist
    ],
)
def test_gallery_block_template_defauflt(context):
    block = GalleryBlock(ImageChooserBlock())
    assert block.get_template(images=None, context=context) == block.meta.template


def test_gallery_block_template_from_theme(mocker):
    mocker.patch("cast.blocks.get_template")
    block = GalleryBlock(ImageChooserBlock())
    template_name = block.get_template(context={"template_base_dir": "vue"})
    assert template_name == "cast/vue/gallery.html"


def test_gallery_block_template_from_plain_theme():
    block = GalleryBlock(ImageChooserBlock())
    template_name = block.get_template(context={"template_base_dir": "plain"})
    assert template_name == "cast/plain/gallery.html"


def test_fallback_repository_uses_isolated_mapping_instances():
    empty_first = EmptyImageRepository()
    empty_second = EmptyImageRepository()
    empty_first.image_by_id[1] = object()
    empty_first.renditions_for_posts[1] = []
    assert empty_second.image_by_id == {}
    assert empty_second.renditions_for_posts == {}


@pytest.fixture
def gallery_template_image():
    return SimpleNamespace(
        pk=7,
        default_alt_text="alt text",
        modal=SimpleNamespace(
            src=SimpleNamespace(avif="https://example.com/modal.avif", jpeg="https://example.com/modal.jpeg"),
            srcset=SimpleNamespace(
                avif="https://example.com/modal.avif 100w", jpeg="https://example.com/modal.jpeg 100w"
            ),
            sizes="100vw",
            width=100,
            height=100,
        ),
        thumbnail=SimpleNamespace(
            src=SimpleNamespace(jpeg="https://example.com/thumb.jpeg"),
            srcset=SimpleNamespace(
                avif="https://example.com/thumb.avif 50w", jpeg="https://example.com/thumb.jpeg 50w"
            ),
            sizes="50vw",
            width=50,
            height=50,
        ),
    )


def test_fallback_gallery_template_uses_bootstrap4_web_component(gallery_template_image):
    html = get_template("cast/gallery.html").render(
        {"block": SimpleNamespace(id="fallback"), "images": [gallery_template_image]}
    )

    assert "<image-gallery-bs4" in html
    assert "</image-gallery-bs4>" in html


@pytest.mark.parametrize(
    "template_name, modal_prefix",
    [
        ("cast/gallery.html", "galleryModal-"),
        ("cast/bootstrap4/gallery.html", "galleryModal-"),
        ("cast/bootstrap4/gallery_htmx.html", "imageGalleryModal-"),
        ("cast/plain/gallery_htmx.html", "imageGalleryModal-"),
    ],
)
@pytest.mark.parametrize(
    "block", [SimpleNamespace(id=None), SimpleNamespace(id=""), None], ids=["none", "empty", "missing"]
)
def test_galleries_without_block_id_get_distinct_ids(template_name, modal_prefix, block, gallery_template_image):
    # Blocks saved without an id rendered galleryModal-None in every gallery on the page.
    def context(index):
        entries = [{"image": gallery_template_image, "caption": caption} for caption in ("", f"Gallery {index}")]
        return {
            "block": block,
            "gallery_entries": entries,
            "image_pks": "7,7",
            "gallery_token": "token",
            "template_base_dir": "plain",
        }

    template = get_template(template_name)
    page = BeautifulSoup("".join(template.render(context(index)) for index in range(3)), "html.parser")
    # The fallback id is derived from the content, so cached and fresh renderings agree.
    assert template.render(context(0)) == template.render(context(0))

    ids = [tag["id"] for tag in page.select("[id]")]
    assert len(ids) == len(set(ids))
    modals = [tag for tag in page.select("[id]") if tag["id"].startswith(modal_prefix)]
    assert len(modals) == 3
    for modal in modals:
        gallery_id = modal["id"].removeprefix(modal_prefix)
        assert re.fullmatch(r"auto-[0-9a-f]{16}", gallery_id)
        links = page.select(f'[data-target="#{modal["id"]}"], [data-hx-target="#{modal["id"]}"]')
        assert len(links) == 2
        if "htmx" in template_name:
            assert all(parse_qs(urlsplit(link["data-hx-get"]).query)["block_id"] == [gallery_id] for link in links)
        if "plain" not in template_name:
            assert [link.img["id"] for link in links] == [f"img-{gallery_id}-0", f"img-{gallery_id}-1"]
            assert links[0].img["data-next"] == f"img-{gallery_id}-1"
            assert modal["aria-labelledby"] == f"galleryModalLabel-{gallery_id}"


@pytest.mark.parametrize(
    "template_name, modal_prefix",
    [
        ("cast/gallery.html", "galleryModal-"),
        ("cast/bootstrap4/gallery_htmx.html", "imageGalleryModal-"),
        ("cast/plain/gallery_htmx.html", "imageGalleryModal-"),
    ],
)
def test_identical_galleries_without_block_id_in_a_body_loop_get_distinct_ids(
    template_name, modal_prefix, gallery_template_image
):
    # Post bodies render each content block inside nested {% for %} loops.
    body = Template(
        "{% for section in sections %}{% for block in section %}{% include template_name %}{% endfor %}{% endfor %}"
    )
    context = {
        "sections": [[SimpleNamespace(id=None), SimpleNamespace(id=None)], [SimpleNamespace(id=None)]],
        "template_name": template_name,
        "gallery_entries": [{"image": gallery_template_image, "caption": ""}],
        "image_pks": "7",
        "gallery_token": "token",
        "template_base_dir": "plain",
    }
    rendered = body.render(Context(context))
    assert body.render(Context(context)) == rendered

    page = BeautifulSoup(rendered, "html.parser")
    modals = [tag for tag in page.select("[id]") if tag["id"].startswith(modal_prefix)]
    assert len({modal["id"] for modal in modals}) == 3
    for modal in modals:
        assert len(page.select(f'[data-target="#{modal["id"]}"], [data-hx-target="#{modal["id"]}"]')) == 1


class StubWagtailImage:
    class File:
        name = "test.jpg"
        url = "https://example.com/test.jpg"

    width = Width(6000)
    height = Height(4000)
    file = File()

    @staticmethod
    def get_renditions(*filter_strings):
        class StubImage:
            url = "https://example.com/test.jpg"
            width = Width(120)

        return {fs: StubImage() for fs in filter_strings}


class Stub1PxImage:
    class File:
        name = "test.jpg"
        url = "https://example.com/test.jpg"

    width = Width(1)
    height = Height(1)
    file = File()

    @staticmethod
    def get_rendition(_filter_string):
        class Avif:
            url = "https://example.com/test.avif"
            width = Width(1)

        return Avif()


class StubRendition:
    def __init__(self, url, filter_spec, width):
        self.url = url
        self.filter_spec = filter_spec
        self.width = width


def test_get_srcset_images_for_slots_use_original_if_image_too_small():
    # Given an image that is too small for the slot
    slot = IMAGE_TYPE_TO_SLOTS["gallery"][0]
    stub_image = Stub1PxImage()
    renditions = {
        "format-avif": StubRendition("https://example.com/test.avif", "format-avif", stub_image.width),
    }
    images_for_slots = get_srcset_images_for_slots(cast(AbstractImage, stub_image), "gallery", renditions=renditions)
    # When we get the srcset images for the slot
    image_for_slot = images_for_slots[slot]
    # Then the image for the slot should be the original image
    assert image_for_slot.src["jpeg"] == "https://example.com/test.jpg"
    assert image_for_slot.srcset["jpeg"] == "https://example.com/test.jpg 1w"
    # And it should have been converted to avif
    assert image_for_slot.src["avif"] == "https://example.com/test.avif"
    assert image_for_slot.srcset["avif"] == "https://example.com/test.avif 1w"


@pytest.mark.parametrize("suffix", ["jpg", "png"])
def test_get_srcset_images_for_slots_shares_one_signed_original_url(mocker, suffix):
    image = Image(file=f"original_images/tiny.{suffix}", width=1, height=1, collection=None)
    storage = mocker.Mock(spec=Storage)
    storage.url.side_effect = lambda name: f"https://example.com/{name}?signature={storage.url.call_count}"
    image.file.storage = storage

    result = get_srcset_images_for_slots(image, "gallery", renditions={})

    assert len(result) > 1
    storage.url.assert_called_once_with(image.file.name)
    url = f"https://example.com/{image.file.name}?signature=1"
    for slot, asset in result.items():
        assert asset.src == {"jpeg": url, "avif": url}
        assert asset.srcset == {"jpeg": f"{url} 1w", "avif": f"{url} 1w"}
        assert (asset.width, asset.height) == (min(slot.width, slot.height), slot.height)


def test_get_srcset_images_for_slots_fallback_uses_renditions(monkeypatch):
    slot = renditions.Rectangle(Width(100), Height(100))

    class StubFilters:
        def __init__(self):
            self.original_format = "jpeg"
            self.image_formats = ["jpeg", "webp", "png"]
            self.format_fallback_specs = {"webp": "format-webp", "png": "format-png"}
            self.slots = [slot]

        def get_fitting_size(self, _slot):
            return renditions.Rectangle(Width(100), Height(100))

        def set_filter_to_url_via_wagtail_renditions(self, image_renditions):
            self.filter_to_url = {spec: rendition.url for spec, rendition in image_renditions.items()}

        def lacks_own_renditions(self, _slot):
            return False

        def get_image_for_slot(self, _slot):
            raise ValueError("no fitting image")

    monkeypatch.setattr(
        renditions.RenditionFilters,
        "from_wagtail_image_with_type",
        classmethod(lambda _cls, *_args, **_kwargs: StubFilters()),
    )

    renditions_map = {
        "format-webp": SimpleNamespace(url="https://example.com/test.webp", width=Width(120)),
    }
    images_for_slots = get_srcset_images_for_slots(
        cast(AbstractImage, Stub1PxImage()),
        "gallery",
        renditions=renditions_map,
    )
    image_for_slot = images_for_slots[slot]
    assert image_for_slot.src["webp"] == "https://example.com/test.webp"
    assert image_for_slot.srcset["webp"] == "https://example.com/test.webp 120w"


@pytest.mark.parametrize("fill_missing_formats", [False, True])
def test_get_srcset_images_for_slots_fills_missing_formats_only_on_request(monkeypatch, fill_missing_formats):
    slot = renditions.Rectangle(Width(100), Height(100))
    slot_url = "https://example.com/slot.jpg"

    class StubFilters:
        def __init__(self):
            self.original_format = "jpeg"
            self.image_formats = ["jpeg", "webp"]
            self.format_fallback_specs = {"webp": "format-webp"}
            self.slots = [slot]
            self.slot_to_fitting_width = {slot: Width(100)}

        def set_filter_to_url_via_wagtail_renditions(self, image_renditions):
            self.filter_to_url = {spec: rendition.url for spec, rendition in image_renditions.items()}

        def lacks_own_renditions(self, _slot):
            return False

        def get_image_for_slot(self, _slot):
            return renditions.ImageForSlot(
                renditions.Rectangle(Width(100), Height(100)),
                {"jpeg": slot_url},
                {"jpeg": f"{slot_url} 100w", "webp": ""},
            )

    renditions_map = {
        "format-webp": SimpleNamespace(url="https://example.com/test.webp", width=Width(120)),
    }
    images_for_slots = get_srcset_images_for_slots(
        cast(AbstractImage, Stub1PxImage()),
        "gallery",
        renditions=renditions_map,
        rendition_filters=cast(renditions.RenditionFilters, StubFilters()),
        fill_missing_formats=fill_missing_formats,
    )

    image_for_slot = images_for_slots[slot]
    assert image_for_slot.src["jpeg"] == slot_url
    if fill_missing_formats:
        assert image_for_slot.src["webp"] == "https://example.com/test.webp"
        assert image_for_slot.srcset["webp"] == "https://example.com/test.webp 120w"
    else:
        assert "webp" not in image_for_slot.src
        assert image_for_slot.srcset["webp"] == ""


class StubBigImage:
    class File:
        name = "test.jpg"
        url = "https://example.com/test.jpg"

    url = "https://example.com/test.jpg"
    width = Width(6000)
    height = Height(4000)
    file = File()

    @staticmethod
    def get_renditions(*filter_strings):
        class StubImage:
            url = "https://example.com/test.jpg"
            width = Width(120)

        return {fs: StubImage() for fs in filter_strings}


def test_get_srcset_images_for_slots_fetched_renditions_not_none():
    [slot] = IMAGE_TYPE_TO_SLOTS["regular"]
    rendition = cast(AbstractRendition, StubBigImage())
    image = cast(AbstractImage, StubBigImage())
    renditions = {
        "width-1110": rendition,
        "width-2220": rendition,
        "width-3330": rendition,
        "width-1110|format-avif": rendition,
        "width-2220|format-avif": rendition,
        "width-3330|format-avif": rendition,
    }
    images_for_slot = get_srcset_images_for_slots(image, "regular", renditions=renditions)
    assert images_for_slot[slot].src["jpeg"] == "https://example.com/test.jpg"


def test_get_srcset_images_for_slots_fetched_renditions_contain_all_filter_strings():
    [slot] = IMAGE_TYPE_TO_SLOTS["regular"]
    rendition = cast(AbstractRendition, StubBigImage())
    image = cast(AbstractImage, StubBigImage())
    all_filter_strings = [
        "width-1110",
        "width-2220",
        "width-3330",
        "width-1110|format-avif",
        "width-2220|format-avif",
        "width-3330|format-avif",
    ]
    fetched_renditions = {fs: rendition for fs in all_filter_strings}
    images_for_slot = get_srcset_images_for_slots(image, "regular", renditions=fetched_renditions)
    assert images_for_slot[slot].src["jpeg"] == "https://example.com/test.jpg"


@pytest.mark.django_db
def test_gallery_block_get_context_parent_context_none():
    """Just make sure parent context is set to {} if it is None."""
    cb = GalleryBlock(ImageChooserBlock())
    context = cb.get_context(Gallery.objects.none(), parent_context=None)
    assert "value" in context

    cb = GalleryBlock(ImageChooserBlock())
    context = cb.get_context([], parent_context={"repository": EmptyImageRepository()})
    assert "value" in context


def test_gallery_block_with_layout_get_template_htmx():
    block = GalleryBlockWithLayout()
    template = block.get_template({"layout": "htmx"}, context={"template_base_dir": "bootstrap4"})
    assert template == "cast/bootstrap4/gallery_htmx.html"


def test_gallery_block_with_layout_get_template_plain_htmx():
    block = GalleryBlockWithLayout()
    template = block.get_template({"layout": "htmx"}, context={"template_base_dir": "plain"})
    assert template == "cast/plain/gallery_htmx.html"


def test_gallery_block_with_layout_get_template_plain_default():
    block = GalleryBlockWithLayout()
    template = block.get_template({"layout": "default"}, context={"template_base_dir": "plain"})
    assert template == "cast/plain/gallery.html"


def test_gallery_block_with_layout_get_template_value_is_none():
    block = GalleryBlockWithLayout()
    template = block.get_template(None, context={"template_base_dir": "bootstrap4"})
    assert template == "cast/bootstrap4/gallery.html"

    template = block.get_template({}, context={"template_base_dir": "bootstrap4"})
    assert template == "cast/bootstrap4/gallery.html"


def test_gallery_block_with_layout_get_empty_images_from_cache():
    block = GalleryBlockWithLayout()

    # no images
    values = block.from_repository_to_python(EmptyImageRepository(), {"gallery": []})
    assert values["gallery"] == []


def test_gallery_block_with_layout_return_early():
    block = GalleryBlockWithLayout()

    # no images
    values = block.bulk_to_python_from_database({"gallery": []})
    assert values == {"gallery": []}

    # real images
    values_in = {"gallery": [Image(id=1, title="Some image", collection=None)]}
    values_out = block.bulk_to_python_from_database(values_in)
    assert values_out == values_in


def test_gallery_block_with_layout_from_repository_to_python():
    block = GalleryBlockWithLayout()
    image = Image(pk=1, collection=None)
    values = {"gallery": [image]}
    result = block.from_repository_to_python(EmptyImageRepository(), values)
    assert result == values


@pytest.mark.django_db
def test_gallery_block_with_layout_bulk_to_python_from_database(image):
    block = GalleryBlockWithLayout()
    values = {"gallery": [{"type": "item", "value": image.pk}]}
    result = block.bulk_to_python_from_database(values)
    assert result == {"gallery": [image]}


@pytest.mark.django_db
def test_gallery_block_with_layout_get_context():
    class Page:
        pk = 1

    class File:
        name = "animated.gif"

    class Image:
        pk = 1
        prev = None
        next = None
        file = File()
        width = 1800
        height = 1200

    class Repository:
        image_by_id = {1: Image()}
        renditions_for_posts = {}

    block = GalleryBlockWithLayout()
    context = block.get_context(
        {"gallery": [{"type": "item", "value": 1}]},
        {"template_base_dir": "bootstrap4", "page": Page(), "repository": Repository()},
    )
    [image] = context["images"]
    assert image is Repository.image_by_id[1]
    # A grey area stands in for the missing JPEG rendition, not the GIF original.
    assert image.modal.src["jpeg"].startswith("data:image/svg+xml,")


@pytest.mark.skipif(
    not hasattr(GalleryImageChooserBlock, "defer_required_validation"),
    reason="wagtail 7.0 has no deferred required validation api",
)
def test_gallery_image_chooser_block_clean_none_with_deferred_validation():
    """
    Explains how None ends up in a gallery: Wagtail's page preview calls
    defer_required_fields() on the form which propagates down the block tree
    and makes an empty image chooser slot clean to None instead of raising.
    """
    block = GalleryImageChooserBlock()
    with pytest.raises(ValidationError):
        block.clean(None)

    block.defer_required_validation()
    try:
        assert block.clean(None) is None
    finally:
        block.restore_deferred_validation()

    with pytest.raises(ValidationError):
        block.clean(None)


def test_gallery_block_with_layout_get_images_from_repository_skips_none():
    block = GalleryBlockWithLayout()

    values = block.from_repository_to_python(EmptyImageRepository(), {"gallery": [None]})
    assert values["gallery"] == []

    # A saved draft revision can serialize an empty slot as a null value.
    values = block.from_repository_to_python(EmptyImageRepository(), {"gallery": [{"type": "item", "value": None}]})
    assert values["gallery"] == []


def test_gallery_block_with_layout_bulk_to_python_from_database_skips_none():
    block = GalleryBlockWithLayout()

    # only empty slots -> empty gallery
    values = block.bulk_to_python_from_database({"gallery": [None]})
    assert values == {"gallery": []}

    # real images mixed with an empty slot -> only the real images
    image = Image(id=1, title="Some image", collection=None)
    values = block.bulk_to_python_from_database({"gallery": [image, None]})
    assert values == {"gallery": [image]}

    # only serialized empty slots -> empty gallery
    values = block.bulk_to_python_from_database({"gallery": [{"type": "item", "value": None}]})
    assert values == {"gallery": []}


@pytest.mark.django_db
def test_gallery_block_with_layout_bulk_to_python_from_database_skips_null_items(image):
    block = GalleryBlockWithLayout()

    values = block.bulk_to_python_from_database(
        {"gallery": [{"type": "item", "value": None}, {"type": "item", "value": image.pk}]}
    )
    assert values == {"gallery": [image]}

    values = block.bulk_to_python_from_database(
        {"gallery": [{"type": "item", "value": image.pk}, {"type": "item", "value": None}]}
    )
    assert values == {"gallery": [image]}


@pytest.mark.django_db
def test_gallery_block_with_layout_get_context_skips_none(image):
    """A gallery containing an empty image chooser slot has to render without raising."""
    block = GalleryBlockWithLayout()

    context = block.get_context(
        {"gallery": [image, None], "layout": "default"},
        parent_context={"repository": EmptyImageRepository(), "template_base_dir": "bootstrap4"},
    )

    assert context["images"] == [image]
    assert context["image_pks"] == str(image.pk)


def test_prepare_context_for_gallery_sets_prev_next(monkeypatch):
    class Image:
        def __init__(self, pk: int):
            self.pk = pk

    images = [Image(1), Image(2), Image(3)]
    context: dict = {}

    def fake_add_image_thumbnails(_images, *, context):
        return None

    monkeypatch.setattr("cast.blocks.add_image_thumbnails", fake_add_image_thumbnails)
    result = prepare_context_for_gallery(images, context)

    assert result["image_pks"] == "1,2,3"
    assert [image.pk for image in result["images"]] == [1, 2, 3]
    assert result["images"][0].prev == ""
    assert result["images"][0].next == "gallery-2"
    assert result["images"][1].prev == "gallery-1"
    assert result["images"][1].next == "gallery-3"
    assert result["images"][2].prev == "gallery-2"
    assert result["images"][2].next == ""


def test_prepare_context_for_gallery_skips_none(monkeypatch):
    class Image:
        def __init__(self, pk: int):
            self.pk = pk

    def fake_add_image_thumbnails(_images, *, context):
        return None

    monkeypatch.setattr("cast.blocks.add_image_thumbnails", fake_add_image_thumbnails)
    result = prepare_context_for_gallery([Image(1), None, Image(2)], {})

    assert result["image_pks"] == "1,2"
    assert result["images"][0].next == "gallery-2"
    assert result["images"][1].prev == "gallery-1"


@pytest.mark.django_db
def test_gallery_block_get_form_state(image):
    block = GalleryBlock(ImageChooserBlock())
    # empty input -> empty output
    items = block.get_form_state([])
    assert items == []

    # input with one item
    items = block.get_form_state([{"type": "item", "value": image.pk}])
    assert items[0]["value"]["id"] == image.pk

    # input with a tuple (to test against else of isinstance)
    items = block.get_form_state((image.pk,))
    assert items[0]["value"]["id"] == image.pk


@pytest.mark.django_db
def test_audio_chooser_from_repository_to_python_database(audio):
    class Repository:
        audio_by_id = {}

    block = AudioChooserBlock()
    model = block.from_repository_to_python(Repository(), audio.pk)
    assert model == audio


def test_audio_chooser_block_from_repository_to_python_return_early():
    class Repository:
        audio_by_id = {}

    audio = Audio(id=1, title="Some audio", collection=None)

    block = AudioChooserBlock()
    model = block.from_repository_to_python(Repository(), audio)
    assert model == audio


def test_audio_chooser_block_get_prep_value_int_or_none():
    # this happens when /api/pages/23/ is called
    block = AudioChooserBlock()
    value = block.get_prep_value(1)
    assert value == 1

    # for coverage test None
    value = block.get_prep_value(None)
    assert value is None


@pytest.mark.django_db
def test_video_chooser_from_repository_to_python_database(video):
    class Repository:
        video_by_id = {}

    block = VideoChooserBlock()
    model = block.from_repository_to_python(Repository(), video.pk)
    assert model == video


def test_video_chooser_block_from_repository_to_python_return_early():
    class Repository:
        video_by_id = {}

    video = Video(id=1, title="Some video", collection=None)

    block = VideoChooserBlock()
    model = block.from_repository_to_python(Repository(), video)
    assert model == video


class EmptyRepository:
    image_by_id: dict = {}
    renditions_for_posts: dict = {}


class Rendition:
    def __init__(self, filter_spec, url):
        self.filter_spec = filter_spec
        self.url = url


@pytest.mark.django_db
def test_image_chooser_block_get_context_image_or_pk(image):
    """Make sure get_context handles both an image or an image pk."""
    cicb = CastImageChooserBlock()
    repository = EmptyRepository()
    repository.image_by_id = {image.pk: image}
    repository.renditions_for_posts = {
        image.pk: [
            Rendition("format-jpeg", "https://example.com/test.jpg"),
            Rendition("format-avif", "https://example.com/test.avif"),
        ]
    }
    context = cicb.get_context(image, parent_context={"repository": repository})
    assert context["value"] == image
    context = cicb.get_context(image.pk, parent_context={"repository": repository})
    assert context["value"] == image


@pytest.mark.django_db
def test_image_chooser_block_get_context_fallback_to_database(image, monkeypatch):
    monkeypatch.setattr(renditions, "DEFAULT_IMAGE_FORMATS", ("jpeg",))
    cicb = CastImageChooserBlock()
    repository = EmptyRepository()
    context = cicb.get_context(image.pk, parent_context={"repository": repository})
    assert context["value"] == image
    assert context["value"].regular.src["jpeg"]


@pytest.mark.django_db
def test_gallery_image_chooser_block_searchable_content(image):
    block = GalleryImageChooserBlock()
    assert block.get_searchable_content(image) == [image.default_alt_text]
    assert block.get_searchable_content({"value": image}) == [image.default_alt_text]


@pytest.mark.django_db
def test_gallery_image_chooser_block_searchable_content_empty():
    block = GalleryImageChooserBlock()
    assert block.get_searchable_content(None) == []


@pytest.mark.django_db
def test_cast_image_chooser_block_searchable_content_empty():
    block = CastImageChooserBlock()
    assert block.get_searchable_content(None) == []


def test_cast_image_chooser_block_render_none_returns_empty():
    """
    Wagtail's preview defers required validation, so an unfilled image chooser
    cleans to None. Rendering it must yield an empty string instead of taking
    the whole page down with an AttributeError.
    """
    block = CastImageChooserBlock()
    assert block.render(None, context={"repository": EmptyImageRepository()}) == ""


@pytest.mark.django_db
def test_cast_image_chooser_block_render_missing_image_returns_empty():
    """A stale pk from a since-deleted image renders as empty instead of raising."""
    # wire the template like default_content_blocks() does, so get_context runs
    block = CastImageChooserBlock(template="cast/image/image.html")
    missing_pk = 999999
    assert not Image.objects.filter(pk=missing_pk).exists()
    assert block.render(missing_pk, context={"repository": EmptyImageRepository()}) == ""


@pytest.mark.django_db
@pytest.mark.parametrize("block_in", ["overview", "detail"])
@pytest.mark.parametrize("player", ["podlove", "custom"])
@pytest.mark.parametrize("media_type", ["audio", "video"])
def test_deleted_media_leaves_the_pages_up(client, blog, audio, video, settings, media_type, player, block_in):
    settings.CAST_AUDIO_PLAYER = player
    media = {"audio": audio, "video": video}[media_type]
    blocks = [{"type": "paragraph", "value": "<p>Still here</p>"}, {"type": media_type, "value": media.pk}]
    post = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="post",
        slug="post",
        body=json.dumps([{"type": block_in, "value": blocks}]),
    )
    media.delete()

    for page in (post, blog):
        response = client.get(page.get_url())
        assert response.status_code == 200
        assert ("Still here" in response.content.decode()) == (page == post or block_in == "overview")


def test_gallery_block_get_prep_value_drops_empty_slots():
    """
    An empty chooser slot serializes as a null item. get_form_state() hides it
    from the editor, so once stored it could never be removed by hand - drop it
    on save instead.
    """
    from wagtail.blocks.list_block import ListValue

    block = GalleryBlock(GalleryImageChooserBlock())
    value = ListValue(
        block,
        values=[
            # a preview form cleans to Image instances and None for empty slots
            Image(id=4594, title="Native image", collection=None),
            # bulk_to_python postpones conversion, so stored values reach
            # get_prep_value as raw item dicts (see GalleryImageChooserBlock)
            {"type": "item", "value": 4595},
            # a stored empty chooser slot is a null-valued item dict
            {"type": "item", "value": None},
            None,
        ],
    )
    prepped = block.get_prep_value(value)
    assert [item["value"] for item in prepped] == [4594, 4595]

    # Wagtail normalizes a missing list value to an empty list.
    assert block.get_prep_value(None) == []


def test_code_block_renders_unlisted_languages_as_plain_text(mocker):
    from cast.blocks import render_code_block_html

    lexer = mocker.spy(__import__("cast.blocks", fromlist=["get_lexer_by_name"]), "get_lexer_by_name")
    html = render_code_block_html("rbcon", "1 + 1")
    assert html == '<div class="highlight"><pre><span></span>1 + 1\n</pre></div>\n'
    assert [call.args[0] for call in lexer.call_args_list] == ["text"]
    assert render_code_block_html(None, None) == '<div class="highlight"><pre><span></span>\n</pre></div>\n'


def test_code_block_language_allowlist_is_configurable(settings):
    from cast.blocks import code_block_language_allowed, render_code_block_html

    assert code_block_language_allowed(" Python ")
    assert not code_block_language_allowed("elixir")
    assert not code_block_language_allowed(42)
    settings.CAST_CODE_BLOCK_LANGUAGES = ["elixir", 7]
    assert code_block_language_allowed("elixir")
    assert not code_block_language_allowed("python")
    assert "<span" in render_code_block_html("elixir", "defmodule X do end").split("</span>", 1)[1]


def test_code_block_oversized_stored_source_is_escaped_without_lexing(settings, mocker):
    from cast.blocks import render_code_block_html

    settings.CAST_CODE_BLOCK_MAX_SOURCE_LENGTH = 10
    highlight = mocker.patch("cast.blocks.highlight")
    html = render_code_block_html("python", "<script>x</script>")
    assert html == '<div class="highlight"><pre><span></span>&lt;script&gt;x&lt;/script&gt;\n</pre></div>\n'
    highlight.assert_not_called()


def test_code_block_highlighting_is_cached(mocker):
    from django.core.cache import cache

    from cast.blocks import render_code_block_html

    cache.clear()
    highlight = mocker.patch("cast.blocks.highlight", return_value="<div>cached</div>")
    assert render_code_block_html("python", "x = 1") == "<div>cached</div>"
    assert render_code_block_html("PYTHON", "x = 1") == "<div>cached</div>"
    assert highlight.call_count == 1
    assert render_code_block_html("python", "x = 2") == "<div>cached</div>"
    assert highlight.call_count == 2


@pytest.mark.parametrize("cache_operation", ["get", "set"])
@pytest.mark.parametrize("block_operation", ["render", "clean"])
@pytest.mark.parametrize("language", ["python", "unknown"])
def test_code_block_cache_outage_preserves_output(mocker, cache_operation, block_operation, language):
    block = CodeBlock()
    value = block.to_python({"language": language, "source": "x = '<tag>'"})
    cache = mocker.patch("cast.blocks.cache")
    cache.get.return_value = None

    operation = getattr(block, block_operation)
    expected = operation(value)
    cache.reset_mock()
    cache_operation_mock = getattr(cache, cache_operation)
    cache_operation_mock.side_effect = OSError("cache unavailable")

    assert operation(value) == expected
    cache.get.assert_called_once()
    if cache_operation == "get":
        cache.set.assert_not_called()
    else:
        cache.set.assert_called_once()


def test_code_block_clean_rejects_oversized_source_and_prerenders(settings, mocker):
    from wagtail.blocks import StructBlockValidationError

    from cast.blocks import CodeBlock

    settings.CAST_CODE_BLOCK_MAX_SOURCE_LENGTH = 5
    block = CodeBlock()
    with pytest.raises(StructBlockValidationError) as excinfo:
        block.clean(block.to_python({"language": "python", "source": "123456"}))
    assert "limited to 5 characters" in str(excinfo.value.block_errors["source"])

    prerender = mocker.patch("cast.blocks.render_code_block_html")
    cleaned = block.clean(block.to_python({"language": "python", "source": "x=1"}))
    assert cleaned["source"] == "x=1"
    prerender.assert_called_once_with("python", "x=1")


def test_code_block_allowlisted_alias_unknown_to_pygments_falls_back_to_text(settings):
    from cast.blocks import render_code_block_html

    settings.CAST_CODE_BLOCK_LANGUAGES = ["not-a-pygments-lexer"]
    html = render_code_block_html("not-a-pygments-lexer", "plain")
    assert html == '<div class="highlight"><pre><span></span>plain\n</pre></div>\n'
