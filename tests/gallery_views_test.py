from io import BytesIO
from urllib.parse import urlencode

import pytest
from bs4 import BeautifulSoup
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import Http404
from django.template import TemplateDoesNotExist
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image as PillowImage
from wagtail.images.models import Image, Rendition

from cast.gallery_tokens import sign_gallery_image_pks
from cast.renditions import RenditionFilters
from cast.views.gallery import (
    GalleryModalForm,
    _resolve_gallery_modal_template,
    gallery_modal,
    get_prev_next_indices,
)


def _gallery_modal_data(
    image_pks: list[int], *, current_image_index: int = 0, block_id: str = "block_id"
) -> dict[str, str]:
    return {
        "current_image_index": str(current_image_index),
        "image_pks": ",".join(str(pk) for pk in image_pks),
        "block_id": block_id,
        "gallery_token": sign_gallery_image_pks(image_pks),
    }


@pytest.fixture
def gallery_duplicate_images(image_1px):
    image1 = Image(file=image_1px, title="Image 1")
    image1.save()

    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00"
        b"\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
        b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc````"
        b"\x00\x00\x00\x05\x00\x01\xa5\xf6E@\x00\x00"
        b"\x00\x00IEND\xaeB`\x82"
    )
    image_2px = SimpleUploadedFile(name="test2.png", content=png, content_type="image/png")
    image2 = Image(file=image_2px, title="Image 2")
    image2.save()

    return image1, image2


def test_gallery_modal_form_happy():
    """#171 Test happy path for gallery modal form."""
    data = _gallery_modal_data([1, 2, 3])
    form = GalleryModalForm(data)
    assert form.is_valid()
    assert form.cleaned_data["image_pks"] == [1, 2, 3]


def test_gallery_modal_form_current_image_not_in_gallery():
    """#171 Test form validation when current image index is out of range."""
    data = _gallery_modal_data([1, 2, 3], current_image_index=3)
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert "current_image_index 3 is out of range for image_pks with length 3" in str(form.errors)


def test_gallery_modal_form_rejects_missing_token():
    data = {"current_image_index": 0, "image_pks": "1,2,3", "block_id": "block_id"}
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert form.errors["gallery_token"][0] == "This field is required."


def test_gallery_modal_form_rejects_tampered_image_pks():
    data = _gallery_modal_data([1, 2, 3])
    data["image_pks"] = "1,2,4"
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert "Gallery token does not match image ids." in str(form.errors)


def test_gallery_modal_form_rejects_malformed_token():
    data = _gallery_modal_data([1, 2, 3])
    data["gallery_token"] = "not-a-valid-token"
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert "Gallery token does not match image ids." in str(form.errors)


def test_gallery_modal_form_current_image_index_required():
    """#171 Test that current_image_index is required."""
    data = _gallery_modal_data([1, 2, 3])
    del data["current_image_index"]
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert form.errors["current_image_index"][0] == "This field is required."


def test_gallery_modal_form_image_pks_empty():
    """#171 Test form with empty image_pks."""
    data = {"current_image_pk": 4, "image_pks": "", "block_id": "block_id"}
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert form.errors["image_pks"][0] == "This field is required."


def test_gallery_modal_form_malicious_input():
    """#171 Test form handles malicious input safely."""
    data = {"current_image_pk": 4, "image_pks": "1,2,3,if(now()=sysdate()", "block_id": "block_id"}
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert form.errors["image_pks"][0] == "Enter a list of image ids."


@pytest.mark.parametrize(
    "current_image_pk,image_pks,expected_prev_next",
    [
        (1, [1], (None, None)),
        (1, [1, 2], (None, 2)),
        (1, [1, 2, 3], (None, 2)),
        (2, [1, 2, 3], (1, 3)),
        (3, [1, 2, 3], (2, None)),
    ],
)
def test_get_prev_next_indices(current_image_pk, image_pks, expected_prev_next):
    """#171 Test get_prev_next_indices function with various inputs."""
    # Convert current_image_pk to index
    current_index = image_pks.index(current_image_pk)
    prev_index, next_index = get_prev_next_indices(image_pks, current_index)
    # Convert indices back to PKs
    prev_pk = image_pks[prev_index] if prev_index is not None else None
    next_pk = image_pks[next_index] if next_index is not None else None
    prev_next = (prev_pk, next_pk)
    assert prev_next == expected_prev_next


@pytest.mark.django_db
def test_htmx_gallery_modal_happy(client, gallery):
    """#171 Test successful HTMX gallery modal request."""
    gallery.create_renditions()
    image_pks = list(gallery.images.values_list("pk", flat=True))
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    url = f"{base_url}?{urlencode(_gallery_modal_data(image_pks))}"
    response = client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db
def test_gallery_modal_skips_deleted_image_in_both_directions(client, gallery_duplicate_images, image):
    first, deleted = gallery_duplicate_images
    data = _gallery_modal_data([first.pk, deleted.pk, image.pk, first.pk])
    deleted.delete()
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})

    response = client.get(base_url, data)
    assert response.status_code == 200
    next_link = BeautifulSoup(response.content, "html.parser").select_one("a.cast-gallery-modal-next")
    assert next_link is not None
    response = client.get(next_link["data-hx-get"])
    assert response.status_code == 200
    assert response.context["current_image"].gallery_index == 2
    assert response.context["current_image"].pk == image.pk
    assert response.context["next_image"].gallery_index == 3
    assert response.context["gallery_token"] == data["gallery_token"]
    assert response.context["image_pks"] == data["image_pks"]

    prev_link = BeautifulSoup(response.content, "html.parser").select_one("a.cast-gallery-modal-prev")
    assert prev_link is not None
    response = client.get(prev_link["data-hx-get"])
    assert response.status_code == 200
    assert response.context["current_image"].gallery_index == 0
    assert response.context["current_image"].pk == first.pk
    assert response.context["gallery_token"] == data["gallery_token"]
    assert client.get(base_url, {**data, "current_image_index": "1"}).status_code == 404


@pytest.mark.django_db
def test_gallery_modal_skips_neighbor_deleted_during_image_load(client, gallery_duplicate_images, image):
    first, deleted = gallery_duplicate_images
    data = _gallery_modal_data([first.pk, deleted.pk, image.pk])
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    image_table = connection.ops.quote_name(Image._meta.db_table)
    title_column = connection.ops.quote_name("title")
    removed = False

    def delete_before_image_load(execute, sql, params, many, context):
        nonlocal removed
        if not removed and sql.startswith("SELECT") and f"{image_table}.{title_column}" in sql:
            removed = True
            deleted.delete()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(delete_before_image_load):
        response = client.get(base_url, data)

    assert removed
    assert response.status_code == 200
    next_link = BeautifulSoup(response.content, "html.parser").select_one("a.cast-gallery-modal-next")
    assert next_link is not None
    response = client.get(next_link["data-hx-get"])
    assert response.status_code == 200
    assert response.context["current_image"].pk == image.pk
    assert response.context["current_image"].gallery_index == 2
    assert response.context["gallery_token"] == data["gallery_token"]


@pytest.mark.django_db
def test_gallery_modal_builds_each_regular_policy_once(client, settings, gallery_duplicate_images, image, mocker):
    settings.CAST_IMAGE_FORMATS = ["jpeg", "png"]
    first, last = gallery_duplicate_images
    rendition = image.get_rendition("format-jpeg")
    build_policy = mocker.spy(RenditionFilters, "from_wagtail_image_with_type")
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})

    response = client.get(base_url, _gallery_modal_data([first.pk, image.pk, last.pk], current_image_index=1))

    assert response.status_code == 200
    assert response.context["current_image"].modal.srcset["jpeg"] == f"{rendition.url} 1w"
    assert response.context["current_image"].modal.src["png"] == image.file.url
    assert response.context["prev_image"].modal.src["png"] == first.file.url
    assert response.context["next_image"].modal.src["png"] == last.file.url
    assert build_policy.call_count == 3


@pytest.mark.django_db
def test_gallery_modal_prefetches_only_regular_renditions(client, settings, gallery_duplicate_images):
    settings.CAST_IMAGE_FORMATS = ["jpeg", "png", "avif"]
    image, _ = gallery_duplicate_images
    modal_rendition = image.get_rendition("format-jpeg")
    unrelated_specs = ("fill-1x1", "max-2x2", "format-webp")
    for spec in unrelated_specs:
        image.get_rendition(spec)
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})

    with CaptureQueriesContext(connection) as queries:
        response = client.get(base_url, _gallery_modal_data([image.pk]))

    assert response.status_code == 200
    picture = BeautifulSoup(response.content, "html.parser")
    assert picture.select_one(".cast-gallery-modal-image")["src"] == modal_rendition.url
    assert picture.select_one(".cast-gallery-modal-image")["srcset"] == f"{modal_rendition.url} 1w"
    assert response.context["current_image"].modal.src["png"] == image.file.url
    assert picture.select_one(".cast-gallery-modal-source")["srcset"] == ""
    table = connection.ops.quote_name(Rendition._meta.db_table)
    [rendition_query] = [query["sql"] for query in queries if f"FROM {table}" in query["sql"]]
    assert f"{connection.ops.quote_name('filter_spec')} IN (" in rendition_query
    assert "'format-jpeg'" in rendition_query
    assert "'format-avif'" in rendition_query
    assert all(spec not in rendition_query for spec in unrelated_specs)


@pytest.mark.django_db
def test_gallery_modal_uses_format_only_when_slot_rendition_is_missing(client, settings):
    settings.CAST_IMAGE_FORMATS = ["jpeg", "png"]
    settings.CAST_REGULAR_IMAGE_SLOT_DIMENSIONS = [(50, 50)]
    data = BytesIO()
    PillowImage.new("RGB", (200, 200)).save(data, "PNG")
    image = Image.objects.create(title="Fallback", file=SimpleUploadedFile("fallback.png", data.getvalue()))
    fallback = image.get_rendition("format-jpeg")
    preferred = image.get_rendition("width-50|format-jpeg")
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    params = _gallery_modal_data([image.pk])

    response = client.get(base_url, params)
    picture = BeautifulSoup(response.content, "html.parser")
    assert picture.select_one(".cast-gallery-modal-image")["src"] == preferred.url
    assert picture.select_one(".cast-gallery-modal-image")["srcset"] == f"{preferred.url} 50w"

    preferred.delete()
    higher_density = image.get_rendition("width-100|format-jpeg")
    response = client.get(base_url, params)
    picture = BeautifulSoup(response.content, "html.parser")
    assert picture.select_one(".cast-gallery-modal-image")["src"] == fallback.url
    assert picture.select_one(".cast-gallery-modal-image")["srcset"] == f"{higher_density.url} 100w"

    higher_density.delete()
    response = client.get(base_url, params)
    picture = BeautifulSoup(response.content, "html.parser")
    assert picture.select_one(".cast-gallery-modal-image")["src"] == fallback.url
    assert picture.select_one(".cast-gallery-modal-image")["srcset"] == f"{fallback.url} 200w"


@pytest.mark.django_db
def test_htmx_gallery_modal_without_token_rejects_arbitrary_image_ids(client, gallery):
    gallery.create_renditions()
    image_pks = ",".join(str(image.pk) for image in gallery.images.all())
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    url = f"{base_url}?current_image_index=0&image_pks={image_pks}&block_id=block_id"

    response = client.get(url)

    assert response.status_code == 400


@pytest.mark.django_db
def test_htmx_gallery_modal_rejects_tampered_image_ids(client, gallery_duplicate_images):
    image1, image2 = gallery_duplicate_images
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    data = _gallery_modal_data([image1.pk])
    data["image_pks"] = str(image2.pk)

    response = client.get(f"{base_url}?{urlencode(data)}")

    assert response.status_code == 400


def test_resolve_gallery_modal_template_falls_back_for_missing_theme(mocker):
    mocker.patch("cast.views.gallery.get_template", side_effect=TemplateDoesNotExist("missing"))

    assert _resolve_gallery_modal_template("theme-without-modal") == "cast/plain/gallery_modal.html"


@pytest.mark.django_db
def test_gallery_modal_falls_back_to_plain_template_for_missing_optional_theme_template(client, gallery, mocker):
    gallery.create_renditions()
    image_pks = list(gallery.images.values_list("pk", flat=True))
    template_base_dir = "theme-without-modal"
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": template_base_dir})
    url = f"{base_url}?{urlencode(_gallery_modal_data(image_pks))}"

    mocker.patch(
        "cast.views.gallery.get_template_base_dir_choices",
        return_value=[("plain", "Plain"), (template_base_dir, "Theme without modal")],
    )

    def fake_get_template(name: str):
        if name == f"cast/{template_base_dir}/gallery_modal.html":
            raise TemplateDoesNotExist(name)
        return object()

    mocker.patch("cast.views.gallery.get_template", side_effect=fake_get_template)

    response = client.get(url)

    assert response.status_code == 200
    assert "cast/plain/gallery_modal.html" in [template.name for template in response.templates]


def test_gallery_modal_invalid_template_base_dir_returns_404():
    request = RequestFactory().get(
        reverse("cast:gallery-modal", kwargs={"template_base_dir": "missing-theme"}),
        {"current_image_index": "0", "image_pks": "1", "block_id": "block_id"},
    )
    with pytest.raises(Http404):
        gallery_modal(request, "missing-theme")


@pytest.mark.django_db
def test_gallery_modal_missing_current_image_returns_404():
    request = RequestFactory().get(
        reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"}),
        _gallery_modal_data([999999]),
    )
    with pytest.raises(Http404):
        gallery_modal(request, "plain")


def test_htmx_gallery_modal_without_current_image_index_invalid(client):
    """#171 Test HTMX request without current_image_index returns 400."""
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    data = _gallery_modal_data([1, 2, 3])
    del data["current_image_index"]
    url = f"{base_url}?{urlencode(data)}"
    response = client.get(url)
    assert response.status_code == 400


@pytest.mark.django_db
class TestGalleryView:
    """#171 Test the gallery view functionality."""

    def test_get_prev_next_indices(self):
        """#171 Test the get_prev_next_indices function."""
        image_pks = [1, 2, 3, 4, 5]

        # Test first image
        prev, next = get_prev_next_indices(image_pks, 0)
        assert prev is None
        assert next == 1

        # Test middle image
        prev, next = get_prev_next_indices(image_pks, 2)
        assert prev == 1
        assert next == 3

        # Test last image
        prev, next = get_prev_next_indices(image_pks, 4)
        assert prev == 3
        assert next is None

        # Test single image
        prev, next = get_prev_next_indices([1], 0)
        assert prev is None
        assert next is None

    def test_gallery_modal_form_validation(self):
        """#171 Test GalleryModalForm validation."""
        # Valid form
        form = GalleryModalForm(_gallery_modal_data([1, 2, 3, 4, 5], current_image_index=2, block_id="test-block"))
        assert form.is_valid()
        assert form.cleaned_data["image_pks"] == [1, 2, 3, 4, 5]
        assert form.cleaned_data["current_image_index"] == 2

        # Invalid index - too high
        form = GalleryModalForm(_gallery_modal_data([1, 2, 3], current_image_index=3, block_id="test-block"))
        assert not form.is_valid()

        # Invalid index - negative
        form = GalleryModalForm(_gallery_modal_data([1, 2, 3], current_image_index=-1, block_id="test-block"))
        assert not form.is_valid()

    def test_gallery_modal_with_duplicate_images(self, gallery_duplicate_images):
        """#171 Test gallery_modal view handles duplicate images correctly."""
        image1, image2 = gallery_duplicate_images
        # Simulate a gallery with duplicate images (same image used multiple times)
        # Pattern: image1, image2, image1, image2, image1
        image_pks = [image1.pk, image2.pk, image1.pk, image2.pk, image1.pk]

        factory = RequestFactory()

        # Test navigation through duplicates
        # Click on the third image (index 2, which is image1)
        request = factory.get(
            reverse("cast:gallery-modal", kwargs={"template_base_dir": "bootstrap4"}),
            _gallery_modal_data(image_pks, current_image_index=2, block_id="test-block"),
        )

        response = gallery_modal(request, "bootstrap4")
        assert response.status_code == 200

    def test_gallery_modal_duplicate_prev_next_indices(self, client, gallery_duplicate_images):
        """#171 Ensure duplicate prev/next indices are preserved in modal context."""
        image1, image2 = gallery_duplicate_images
        image_pks = [image1.pk, image2.pk, image1.pk, image2.pk, image1.pk]
        current_image_index = 2
        block_id = "test-block"

        base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "bootstrap4"})
        url = f"{base_url}?{urlencode(_gallery_modal_data(image_pks, current_image_index=current_image_index, block_id=block_id))}"
        response = client.get(url)

        assert response.status_code == 200
        assert response.context is not None
        assert "gallery_token=" in response.content.decode("utf-8")
        prev_image = response.context["prev_image"]
        next_image = response.context["next_image"]
        assert prev_image.gallery_index == 1
        assert next_image.gallery_index == 3
        assert prev_image.pk == image2.pk
        assert next_image.pk == image2.pk

    def test_gallery_modal_invalid_request(self):
        """#171 Test gallery_modal view returns 400 for invalid requests."""
        factory = RequestFactory()

        # Missing required parameters
        request = factory.get(
            reverse("cast:gallery-modal", kwargs={"template_base_dir": "bootstrap4"}),
            {"image_pks": "1,2,3"},  # missing current_image_index and block_id
        )

        response = gallery_modal(request, "bootstrap4")
        assert response.status_code == 400


def _signed_at(monkeypatch, timestamp: float, image_pks: list[int]) -> str:
    from types import SimpleNamespace

    monkeypatch.setattr("django.core.signing.time", SimpleNamespace(time=lambda: timestamp))
    return sign_gallery_image_pks(image_pks)


def test_gallery_token_expires_after_configured_max_age(monkeypatch, settings):
    from types import SimpleNamespace

    from cast.gallery_tokens import gallery_image_pks_match_token

    token = _signed_at(monkeypatch, 1_000_000.0, [1, 2])
    monkeypatch.setattr("django.core.signing.time", SimpleNamespace(time=lambda: 1_000_000.0 + 24 * 60 * 60 - 1))
    assert gallery_image_pks_match_token(token, [1, 2])
    monkeypatch.setattr("django.core.signing.time", SimpleNamespace(time=lambda: 1_000_000.0 + 24 * 60 * 60 + 1))
    assert not gallery_image_pks_match_token(token, [1, 2])

    settings.CAST_GALLERY_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
    assert gallery_image_pks_match_token(token, [1, 2])


def test_gallery_modal_form_rejects_expired_token(monkeypatch):
    from types import SimpleNamespace

    data = _gallery_modal_data([1, 2, 3])
    data["gallery_token"] = _signed_at(monkeypatch, 1_000_000.0, [1, 2, 3])
    monkeypatch.setattr("django.core.signing.time", SimpleNamespace(time=lambda: 1_000_000.0 + 2 * 24 * 60 * 60))
    form = GalleryModalForm(data)
    assert not form.is_valid()
    assert "Gallery token does not match image ids." in str(form.errors)


@pytest.mark.parametrize(
    "field,value", [("image_pks", "1," * 500 + "1"), ("image_pks", "1" * 11000), ("gallery_token", "x" * 20000)]
)
def test_gallery_admission_precedes_conversion_and_signature(field, value, mocker):
    data = _gallery_modal_data([1])
    data[field] = value
    if field == "image_pks":
        convert = mocker.patch("cast.views.gallery.int", side_effect=AssertionError("conversion"), create=True)
    decode = mocker.patch("cast.gallery_tokens.signing.loads", side_effect=AssertionError("signature"))
    assert not GalleryModalForm(data).is_valid()
    if field == "image_pks":
        convert.assert_not_called()
    decode.assert_not_called()


def test_gallery_signing_rejects_oversized_editor_gallery():
    from django.core.exceptions import ValidationError

    with pytest.raises(ValidationError, match="500"):
        sign_gallery_image_pks(range(501))


def test_maximum_gallery_signing_and_navigation():
    from cast.gallery_tokens import gallery_image_pks_match_token

    ids = list(range(1, 501))
    data = _gallery_modal_data(ids, current_image_index=250)
    form = GalleryModalForm(data)
    assert form.is_valid(), form.errors
    assert get_prev_next_indices(form.cleaned_data["image_pks"], 250) == (249, 251)
    assert not gallery_image_pks_match_token("x" * 16001, ids)


def test_gallery_editor_reports_cardinality_limit():
    from wagtail.blocks import CharBlock, ListBlockValidationError

    from cast.blocks import GalleryBlock

    block = GalleryBlock(CharBlock())
    with pytest.raises(ListBlockValidationError) as error:
        block.clean(["synthetic"] * 501)
    assert "500" in str(error.value.non_block_errors)


def test_gallery_rejects_overlong_individual_id():
    data = _gallery_modal_data([1])
    data["image_pks"] = "1" * 21
    assert not GalleryModalForm(data).is_valid()


def test_raw_gallery_token_budget_precedes_whitespace_normalization(mocker):
    data = _gallery_modal_data([1])
    data["gallery_token"] = " " * 16000 + data["gallery_token"]
    decode = mocker.patch("cast.gallery_tokens.signing.loads")
    assert not GalleryModalForm(data).is_valid()
    decode.assert_not_called()


@pytest.mark.parametrize(
    "block_id",
    [
        "2f1c8a5e-7b3d-4c1e-9a0f-1d2e3f4a5b6c",  # Wagtail block id (UUID)
        "None",  # legacy StreamField block without an id
        "test-block",
        "block_id",
    ],
)
def test_gallery_modal_form_accepts_real_block_ids(block_id):
    form = GalleryModalForm(_gallery_modal_data([1, 2, 3], block_id=block_id))
    assert form.is_valid(), form.errors
    assert form.cleaned_data["block_id"] == block_id


@pytest.mark.parametrize(
    "block_id",
    [
        "a,b",
        "x[key=='ArrowLeft']",
        "a&current_image_index=0",
        "a b",
        " leading",
        "trailing\n",
        "a" * 65,
        "",
    ],
)
def test_gallery_modal_form_rejects_unsafe_block_ids(block_id):
    form = GalleryModalForm(_gallery_modal_data([1, 2, 3], block_id=block_id))
    assert not form.is_valid()
    assert "block_id" in form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("block_id", ["a,b", "a[alert(1)]", "a&b=c", "a b"])
def test_gallery_modal_view_rejects_unsafe_block_id(client, block_id):
    base_url = reverse("cast:gallery-modal", kwargs={"template_base_dir": "plain"})
    response = client.get(f"{base_url}?{urlencode(_gallery_modal_data([1], block_id=block_id))}")
    assert response.status_code == 400
