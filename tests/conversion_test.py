"""The way to the conversion service and back, with images: waiting, errors, cleaning up, and what pages show."""

import json
import logging
from datetime import timedelta
from io import BytesIO, StringIO
from threading import Barrier, Event
from time import sleep

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django_tasks.backends.immediate import ImmediateBackend
from PIL import Image as PillowImage
from wagtail.images.models import Image, Rendition

from cast import conversion, image_conversion
from cast.conversion import look_after_jobs, resume
from cast.image_conversion import ADMIN_THUMBNAIL, get_job, get_request, get_state_text, is_waiting, order_renditions
from cast.models import ConversionJob, NewsletterIssue
from cast.rendition_tasks import queue_draft_renditions
from cast.renditions import RenditionFilters, get_cover_image_url, get_rendition_or_none
from tests.factories import PostFactory
from tests.replaced_image_test import picture

pytestmark = pytest.mark.django_db

State = ConversionJob.State


def make_image(name="beach.jpg", image_format="JPEG", size=(1800, 1200)):
    return Image.objects.create(title="At the beach", file=ContentFile(picture(image_format, size=size), name=name))


def needed(image, image_type="gallery"):
    return set(RenditionFilters.from_wagtail_image_with_type(image, image_type).filter_strings)


def stored(image):
    """The renditions for visitors. Each job makes the thumbnail of the CMS as well."""
    specs = Rendition.objects.filter(image=image).exclude(filter_spec=ADMIN_THUMBNAIL)
    return set(specs.values_list("filter_spec", flat=True))


def replace(image):
    image.file = ContentFile(picture("JPEG", "blue"), name="another.jpg")
    image.save()


def order(image, *specs, **options):
    with TestCase.captureOnCommitCallbacks(execute=True):
        return order_renditions(image, specs or ["width-320|format-avif"], **options)


@pytest.fixture
def visit(client):
    def visit(post):
        with TestCase.captureOnCommitCallbacks(execute=True):
            return client.get(post.get_url()).content.decode()

    return visit


@pytest.fixture
def no_scaling(monkeypatch):
    """The site must not create any rendition itself."""

    def fail(self, filter, **kwargs):
        raise AssertionError(f"The site creates {filter.spec} itself.")

    monkeypatch.setattr(Image, "generate_rendition_file", fail)


@pytest.fixture
def superuser(admin_client, admin_user):
    admin_user.is_superuser = True
    admin_user.save()
    return admin_client


@pytest.fixture
def publish(blog):
    def create(*images, slug="photos", **kwargs):
        gallery = {"layout": "default", "gallery": [{"type": "item", "value": image.pk} for image in images]}
        body = [{"type": "overview", "value": [{"type": "gallery", "value": gallery}]}]
        with TestCase.captureOnCommitCallbacks(execute=True):
            post = PostFactory(owner=blog.owner, parent=blog, title=slug, slug=slug, body=json.dumps(body), **kwargs)
            post.save_revision().publish()
        return post

    return create


# From the post to the finished sizes


def test_one_job_per_photo_creates_all_sizes_as_wagtail_would(service, publish, no_scaling):
    images = [make_image("beach.jpg"), make_image("dunes.png", "PNG")]
    publish(*images)
    service.settle()

    assert len(service.bodies) == len(images) == service.count("DELETE")
    assert service.jobs == {} and not ConversionJob.objects.exists()
    for image in images:
        assert stored(image) >= needed(image)
        for rendition in image.renditions.exclude(filter_spec__startswith="max-"):
            with PillowImage.open(rendition.file) as result:
                assert result.size == (rendition.width, rendition.height)
            stem, _, rest = rendition.file.name.rpartition("/")[2].partition(".")
            assert stem in image.file.name and rest.startswith(rendition.filter_spec.split("|")[0])
            assert rendition.focal_point_key == ""


def test_the_service_learns_nothing_about_the_photo(service, publish):
    publish(make_image("grandma-at-home.jpg"), slug="secret-title")
    service.settle()
    told = json.dumps(service.bodies) + str(service.requests)
    assert not any(word in told for word in ("grandma", "beach", "secret", ".jpg", "original_images"))


def test_what_exists_is_neither_ordered_nor_changed(service, publish, settings):
    image = make_image()
    address = settings.CAST_MEDIAHELM_API_BASE
    settings.CAST_MEDIAHELM_API_BASE = ""
    before = {spec: image.get_rendition(spec).file.name for spec in needed(image)}
    settings.CAST_MEDIAHELM_API_BASE = address
    publish(image)
    service.settle()
    assert service.requests == []
    assert {r.filter_spec: r.file.name for r in image.renditions.all()} == before


def test_without_the_service_nothing_is_ordered(image, settings):
    assert order(image, "width-320") == {"width-320"}
    assert get_rendition_or_none(image, "max-10x10") is not None
    assert not ConversionJob.objects.exists() and get_state_text(image) == ""


# Waiting


def test_visitors_see_the_original_as_long_as_no_machine_is_on(service, publish, visit, no_scaling):
    service.machines_are_on = False
    photo, heic = make_image(), make_image("IMG_1.heic", "HEIF")
    post = publish(photo, heic)
    service.settle()
    assert ConversionJob.objects.filter(state=State.WAITING).count() == 2 == len(service.jobs)

    html = visit(post)
    assert photo.file.url in html
    assert ".heic" not in html and "data:image/svg+xml," in html

    service.machines_are_on = True
    service.settle()
    html = visit(post)
    assert photo.file.url not in html and "data:image/svg+xml," not in html and ".heic" not in html


def test_the_preview_of_a_heic_is_the_one_from_the_cms(service, publish, visit):
    service.machines_are_on = False
    heic = make_image("IMG_1.heic", "HEIF")
    small = heic.get_rendition("max-165x165")  # Wagtail does this in its own pages
    html = visit(publish(heic))
    assert small.url in html and ".heic" not in html


def test_an_unreachable_service_is_asked_less_and_less_often(service, caplog):
    address, conversion_url = service.url, "http://127.0.0.1:9"
    from django.conf import settings

    settings.CAST_MEDIAHELM_API_BASE = conversion_url
    images = [make_image(f"{number}.jpg") for number in range(3)]
    for image in images:
        order(image)
    pauses = []
    for _ in range(16):
        service.run()
        *_, following = service.tasks.results
        pauses.append(following.args[2])
        assert len(service.tasks.results) == 2, "one that goes on and one in case the worker dies"
    assert pauses == sorted(pauses) and pauses[0] < 2 and pauses[-1] == conversion.LONGEST_PAUSE
    assert {job.state for job in ConversionJob.objects.all()} == {State.WAITING}
    assert not any(ConversionJob.objects.values_list("tries", flat=True)), "that is no failure of the job"
    assert "wait for the service: unreachable" in caplog.text

    settings.CAST_MEDIAHELM_API_BASE = address
    service.settle()
    assert all(stored(image) for image in images) and not service.tasks.results


@pytest.mark.parametrize("status, code", [(429, "quota_exceeded"), (503, "busy"), (503, "storage_full"), (503, "")])
@pytest.mark.parametrize("method", ["POST", "PUT", "GET", "DELETE"])
def test_a_busy_service_only_delays(service, method, status, code):
    image = make_image()
    order(image)
    service.refuse(method, status, code)
    service.settle()
    assert stored(image) == {"width-320|format-avif"}
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_a_wrong_key_waits_for_the_operator_and_is_not_logged(service, settings, caplog):
    caplog.set_level(logging.DEBUG)
    settings.CAST_MEDIAHELM_API_KEY = "a-wrong-key"
    order(make_image())
    service.run()
    assert "unauthorized" in caplog.text and "ERROR" in caplog.text
    assert "a-wrong-key" not in caplog.text
    assert ConversionJob.objects.get().state == State.WAITING


def test_a_wrong_key_does_not_forget_what_has_to_be_deleted(service, settings, caplog):
    image = make_image()
    order(image)
    service.run()
    key, settings.CAST_MEDIAHELM_API_KEY = settings.CAST_MEDIAHELM_API_KEY, "a-wrong-key"
    image.delete()
    service.settle(2)
    assert "unauthorized" in caplog.text and len(service.jobs) == 1
    settings.CAST_MEDIAHELM_API_KEY = key
    service.settle()
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_the_worker_is_free_between_two_looks(service):
    service.machines_are_on = False
    order(make_image())
    service.run()
    service.run()
    following = service.tasks.results[-1]
    assert following.task.run_after > timezone.now()
    assert following.task.priority < 0, "mails go first"


def test_a_backend_without_priorities_gets_none(service, mocker):
    mocker.patch.object(type(service.tasks), "supports_priority", False, create=True)
    order(make_image())
    assert service.tasks.results[-1].task.priority == 0


@pytest.fixture
def slow_steps(monkeypatch):
    """A run has time for one step only. Return the images in the order in which runs look at them."""
    now, seen, take_step = [0], [], conversion._take_step

    def take_long(client, job, deadline):
        seen.append(job.object_id)
        moved = take_step(client, job, deadline)
        now[0] += 60
        return moved

    monkeypatch.setattr(conversion, "monotonic", lambda: now[0])
    monkeypatch.setattr(conversion, "_take_step", take_long)
    return seen


def test_a_long_run_makes_room_for_mails(service, slow_steps):
    order(make_image())
    order(make_image("second.jpg"))
    service.run()
    following = service.tasks.results[-1]
    assert len(slow_steps) == 1 and following.args[2] == 0
    service.settle(12)
    assert Rendition.objects.count() == 4


def test_many_waiting_images_neither_block_new_ones_nor_the_worker(service, slow_steps):
    service.machines_are_on = False
    first, second = make_image("first.jpg"), make_image("second.jpg")
    order(first)
    order(second)
    service.settle(8)
    assert slow_steps[-2:] in ([first.pk, second.pk], [second.pk, first.pk]), "they take turns"
    assert service.tasks.results[-1].args[2] > 1, "nothing happens, so the pause gets longer"
    new = make_image("new.jpg")
    order(new)
    service.run()
    assert slow_steps[-1] == new.pk


def test_a_request_never_talks_to_the_service(service, settings, caplog):
    """An immediate backend would run the task within the request."""
    settings.CAST_RENDITION_TASK_BACKEND = "default"
    assert isinstance(look_after_jobs.using(backend="default").get_backend(), ImmediateBackend)
    order(make_image())
    assert service.requests == [] and "has to be a database backend" in caplog.text


def test_a_broken_queue_does_not_disturb_the_editor(service, mocker, caplog):
    mocker.patch.object(service.tasks, "enqueue", side_effect=RuntimeError)
    order(make_image())
    assert "Could not queue the conversions" in caplog.text
    mocker.stopall()
    second = make_image("second.jpg")
    order(second)
    service.settle()
    assert stored(second) and Rendition.objects.count() == 4, "the next one takes it along"


# Workers that die or overtake each other


def test_a_dead_worker_is_replaced(service, mocker):
    image = make_image()
    order(image)
    mocker.patch("cast.conversion._work", side_effect=SystemExit)
    with pytest.raises(SystemExit):
        service.run()
    mocker.stopall()
    [rescue] = service.tasks.results
    assert rescue.task.run_after - timezone.now() > timedelta(minutes=9)
    service.settle()
    assert stored(image)


def test_a_worker_leaves_the_jobs_that_another_one_has(service, monkeypatch):
    first, second = make_image("first.jpg"), make_image("second.jpg")
    order(first)
    order(second)
    seen = []

    def take_step(client, job, deadline):
        seen.append(job.object_id)
        resume("default")  # an editor uploads something, so a newer task takes over
        return True

    monkeypatch.setattr(conversion, "_take_step", take_step)
    service.run()
    assert seen == [first.pk]
    assert conversion._claim(ConversionJob.objects.get(object_id=second.pk).pk, "default") is not None
    assert conversion._claim(ConversionJob.objects.get(object_id=second.pk).pk, "default") is None


def test_results_that_arrive_twice_are_stored_once(service, monkeypatch):
    """Storing took so long that a second worker began as well."""
    image = make_image()
    order(image)
    service.run()

    def download():
        service.on_download = lambda: None
        ConversionJob.objects.update(not_before=None)
        conversion._work(ConversionJob.objects.get().run, "default", 0)

    # In the threads of the server and of the downloads the test database cannot be used, so the second
    # worker comes in here.
    store = image_conversion.store

    def store_twice(*arguments):
        monkeypatch.setattr(image_conversion, "store", store)
        download()
        store(*arguments)

    monkeypatch.setattr(image_conversion, "store", store_twice)
    service.settle()
    assert Rendition.objects.count() == 2
    assert service.jobs == {} and not ConversionJob.objects.exists()


# Errors


def test_the_sizes_of_a_photo_are_downloaded_and_stored_at_the_same_time(service, monkeypatch):
    """One after the other, the way to the service and to the storage takes seconds for each photo."""
    image = make_image()
    order(image, "width-320|format-avif", "width-640|format-avif", "width-960|format-avif")
    service.run()
    together = Barrier(4, timeout=10)  # with the thumbnail of the CMS
    service.on_download = together.wait
    save = Storage.save

    def save_together(self, *args, **kwargs):
        together.wait()
        return save(self, *args, **kwargs)

    monkeypatch.setattr(Storage, "save", save_together)
    service.settle()
    assert Rendition.objects.count() == 4
    for rendition in Rendition.objects.exclude(filter_spec=ADMIN_THUMBNAIL):
        assert rendition.filter_spec == f"width-{rendition.width}|format-avif"


def test_a_size_that_cannot_be_stored_leaves_no_files(service, monkeypatch):
    image = make_image()
    order(image, "width-320|format-avif", "width-640|format-avif", "width-960|format-avif")
    service.run()
    storage = Rendition._meta.get_field("file").storage
    save, saved, others_begin = Storage.save, [], Event()

    def save_some(self, name, *args, **kwargs):
        if "width-640" in name:
            others_begin.set()
            raise OSError("full")
        assert others_begin.wait(10)
        sleep(0.05)  # still busy when the other one has failed
        saved.append(save(self, name, *args, **kwargs))
        return saved[-1]

    monkeypatch.setattr(Storage, "save", save_some)
    service.settle()
    assert saved and not any(storage.exists(name) for name in saved)
    assert not Rendition.objects.exists() and ConversionJob.objects.get().tries == 1


def test_a_job_that_expired_is_sent_again(service):
    service.machines_are_on = False
    image = make_image()
    order(image)
    service.settle()
    service.expire()
    service.machines_are_on = True
    service.run()
    assert not stored(image)
    service.wake()
    service.settle()
    assert stored(image) and len(service.bodies) == 2


def test_a_lost_answer_does_not_create_a_second_job(service):
    image = make_image()
    order(image)
    service.machines_are_on = False
    service.run()
    ConversionJob.objects.update(remote_id="")  # the worker died before it could note the answer
    service.run()
    assert len(service.jobs) == 1 and len(service.bodies) == 2
    service.machines_are_on = True
    service.settle()
    assert stored(image) and service.jobs == {}


def test_a_broken_upload_goes_on_where_it_ended(service, monkeypatch):
    monkeypatch.setattr(conversion, "PIECE_BYTES", 5000)
    image = make_image()
    order(image)
    service.refuse("PUT", 400, "upload_incomplete")
    service.run()
    [job] = service.jobs.values()
    job["content"] += image.file.read()[:7000]
    service.settle()
    offsets = [int(path.partition("=")[2]) for method, path in service.requests if method == "PUT"]
    assert offsets == [0, *range(7000, image.file.size, 5000)]
    assert stored(image)


def test_the_last_byte_was_there_but_not_the_answer(service):
    image = make_image()
    order(image)
    service.refuse("PUT", 503, "busy")
    service.run()
    [job] = service.jobs.values()
    job["content"] += image.file.read()
    service.settle()
    assert stored(image)


def test_an_answer_that_disagrees_about_the_offset_ends_the_upload(service, monkeypatch, mocker):
    monkeypatch.setattr(conversion, "PIECE_BYTES", 5000)
    order(make_image())
    send = mocker.patch.object(conversion.MediahelmClient, "send", return_value={"received": 1})
    service.run()
    assert send.call_count == 1


def test_a_damaged_download_is_never_stored(service):
    image = make_image()
    order(image)
    service.damages_downloads = True
    service.settle()
    job = ConversionJob.objects.get()
    assert not stored(image) and job.tries == 1 and job.not_before > timezone.now()
    service.damages_downloads = False
    service.wake()
    service.settle()
    assert stored(image)


def test_an_original_that_cannot_be_read_is_tried_again_but_not_forever(service, mocker, caplog):
    image = make_image()
    order(image)
    storage = mocker.patch("cast.image_conversion.get_storage").return_value
    storage.size.return_value = image.file.size
    storage.open.side_effect = PermissionError
    for _ in range(conversion.MAX_TRIES):
        service.wake()
        service.run()
    job = ConversionJob.objects.get()
    assert (job.state, job.error_code) == (State.FAILED, "crashed")
    assert "administrator" in get_state_text(image) and "PermissionError" in caplog.text
    service.settle()
    assert service.jobs == {}


def test_an_original_that_became_shorter_ends_the_request(service, mocker):
    image = make_image()
    order(image)
    storage = mocker.patch("cast.image_conversion.get_storage").return_value
    storage.size.return_value, storage.open.side_effect = 10**6, image.file.storage.open
    service.run()
    assert ConversionJob.objects.get().tries == 1


def test_a_missing_original_is_named(service):
    image = make_image()
    order(image)
    image.file.storage.delete(image.file.name)
    service.settle()
    assert "The uploaded file is missing." in get_state_text(image)
    assert service.requests == [] and not service.tasks.results


def test_a_damaged_photo_is_not_ordered_again_by_itself(service, publish, visit):
    image = make_image()
    service.failure = {"code": "bad_input", "retry": False}
    post = publish(image)
    service.settle()
    assert service.jobs == {} and "damaged" in get_state_text(image)
    assert image.file.url in visit(post)
    cache.clear()
    visit(post)
    service.settle()
    assert len(service.bodies) == 1

    service.failure = None
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command("sync_renditions", stdout=StringIO())
    service.settle()
    assert stored(image) >= needed(image) and get_state_text(image) == ""


def test_ordering_again_does_not_forget_the_copy_at_the_service(service):
    """The service was gone right after it had said that the file is damaged."""
    image = make_image()
    order(image)
    service.failure = {"code": "bad_input", "retry": False}
    service.refuse("DELETE", 503, "busy")
    service.run()
    service.run()
    assert ConversionJob.objects.get().state == State.FAILED and len(service.jobs) == 1

    service.failure = None
    order(image, again=True)
    service.settle()
    assert stored(image) and get_state_text(image) == ""
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_machines_that_broke_down_get_another_chance(service):
    image = make_image()
    order(image)
    service.failure = {"code": "interrupted", "retry": True}
    service.settle()
    assert ConversionJob.objects.get().tries == 1 and service.jobs == {}
    service.failure = None
    service.wake()
    service.settle()
    assert stored(image)


def test_a_file_that_the_service_refuses_fails(service):
    image = make_image()
    order(image)
    service.refuse("POST", 413, "input_too_large", retry=False)
    service.refuse("POST", 413, "input_too_large", retry=False)
    service.settle()
    assert "too large" in get_state_text(image) and not service.tasks.results


# Cleaning up


@pytest.mark.parametrize("answer_was_lost", [False, True])
@pytest.mark.parametrize("change", ["delete", "replace"])
def test_nobody_wants_the_results_anymore(service, change, answer_was_lost):
    service.machines_are_on = False
    image = make_image()
    order(image)
    service.settle(2)
    assert len(service.jobs) == 1
    if answer_was_lost:
        ConversionJob.objects.update(remote_id="")
    if change == "delete":
        image.delete()
    else:
        replace(image)
    service.settle(2)
    assert service.jobs == {} and not ConversionJob.objects.exists() and not Rendition.objects.exists()


def test_an_image_that_was_replaced_before_anything_was_sent(service):
    image = make_image()
    order(image)
    image.delete()
    service.settle()
    assert service.requests == [] and not ConversionJob.objects.exists()


def test_a_photo_that_was_replaced_during_the_download_is_not_shown(service, monkeypatch):
    image = make_image()
    order(image)
    service.run()
    store = image_conversion.store

    def replace_and_store(*arguments):
        replace(image)
        store(*arguments)

    monkeypatch.setattr(image_conversion, "store", replace_and_store)
    service.settle()
    assert not Rendition.objects.exists() and service.jobs == {}


def test_notes_about_old_failures_disappear(service):
    service.failure = {"code": "bad_input", "retry": False}
    replaced, deleted, image = (make_image(f"{name}.jpg") for name in "abc")
    for item in (replaced, deleted):
        order(item)
    service.settle()
    assert ConversionJob.objects.filter(state=State.FAILED).count() == 2
    deleted.delete()
    replace(replaced)
    service.failure = None
    order(image)
    order(replaced)
    service.settle()
    assert not ConversionJob.objects.exists()


def test_turning_the_service_off_leaves_the_jobs_until_it_is_on_again(service, settings):
    image = make_image()
    order(image)
    key, settings.CAST_MEDIAHELM_API_KEY = settings.CAST_MEDIAHELM_API_KEY, ""
    service.settle()
    assert service.requests == [] and ConversionJob.objects.exists()
    settings.CAST_MEDIAHELM_API_KEY = key
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command("convert_videos", stdout=StringIO())
    service.settle()
    assert stored(image)


# What is ordered


@pytest.mark.parametrize(
    "spec, name, expected",
    [
        ("width-1110|format-avif", "a.jpg", {"width": 1110, "format": "avif", "quality": 60}),
        ("max-165x165", "a.JPEG", {"max": [165, 165], "format": "jpeg", "quality": 76}),
        ("max-165x165", "a.heic", {"max": [165, 165], "format": "jpeg", "quality": 76}),
        ("width-10|srgb", "a.webp", {"width": 10, "format": "webp", "quality": 80, "srgb": True}),
        ("original|format-jpeg|jpegquality-70", "a.png", {"format": "jpeg", "quality": 70}),
        ("format-webp|avifquality-5", "a.heif", {"format": "webp", "quality": 80}),
        ("width-10", "a.avif", {"width": 10, "format": "avif", "quality": 60}),
        ("max-165x165", "a.png", None),
        ("width-10", "a.gif", None),
        ("width-10|format-jpeg", "a.svg", None),
        ("fill-400x400|format-webp", "a.jpg", None),
        ("width-10|max-5x5|format-jpeg", "a.jpg", None),
        ("width-10|format-png", "a.jpg", None),
        ("width-10|format-webp-lossless", "a.jpg", None),
        ("width-10|format-jpeg|bgcolor-fff", "a.jpg", None),
        ("width-10|jpegquality-0", "a.jpg", None),
    ],
)
def test_filters_in_the_words_of_the_service(settings, spec, name, expected):
    settings.WAGTAILIMAGES_AVIF_QUALITY = 60
    assert get_request(spec, name) == expected


def test_the_formats_that_a_site_converts_are_respected(settings):
    settings.WAGTAILIMAGES_FORMAT_CONVERSIONS = {"webp": "jpeg", "heic": "webp"}
    assert get_request("width-10", "a.webp")["format"] == "jpeg"
    assert get_request("width-10", "a.heif")["format"] == "webp"


def test_nothing_is_ordered_twice(service):
    image = make_image()
    assert order(image, "width-100", "fill-10x10") == {"fill-10x10"}
    order(image, "width-100")
    assert ConversionJob.objects.count() == 1 and not ConversionJob.objects.get().is_for_page
    order(image, "width-100", "width-200", is_for_page=True)
    specs = [job.filter_specs for job in ConversionJob.objects.order_by("pk")]
    assert specs == [["width-100", ADMIN_THUMBNAIL], ["width-200"]]
    assert all(ConversionJob.objects.values_list("is_for_page", flat=True))


def test_a_job_has_at_most_as_many_sizes_as_the_service_takes(service):
    order(make_image(), *(f"width-{width}" for width in range(100, 160)))
    assert sorted(len(job.filter_specs) for job in ConversionJob.objects.all()) == [11, 50]


def test_the_site_only_creates_what_the_service_cannot(service, publish, settings):
    settings.CAST_IMAGE_FORMATS = ["png", "avif"]
    image = make_image("drawing.png", "PNG")
    publish(image)
    service.settle()
    assert stored(image) >= needed(image)
    [body] = service.bodies
    assert {rendition["format"] for rendition in body["renditions"]} == {"avif"}


def test_drafts_order_the_thumbnail_of_the_cms_as_well(service):
    image = make_image()
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert queue_draft_renditions(image, {"gallery"}, "default") is True
        assert queue_draft_renditions(image, {"gallery"}, "default") is True
    service.failure = {"code": "bad_input", "retry": False}
    service.settle()
    assert len(service.bodies) == 1
    assert queue_draft_renditions(image, {"gallery"}, "default") is False

    service.failure = None
    order(image, *needed(image), again=True)
    service.settle()
    assert stored(image) == needed(image)
    assert image.renditions.filter(filter_spec=ADMIN_THUMBNAIL).exists()


def test_a_draft_with_sizes_that_only_the_site_can_make(service, settings):
    settings.CAST_IMAGE_FORMATS = ["png", "avif"]
    image = make_image("drawing.png", "PNG")
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert queue_draft_renditions(image, {"gallery"}, "default") is True
    service.settle()
    assert stored(image) == needed(image)


# Pages


def test_only_public_images_empty_the_page_cache(service, publish, mocker):
    claim = mocker.patch("cast.models.image_renditions.claim_row_write")
    draft, page, public = (make_image(f"{name}.jpg") for name in "abc")
    order(draft)
    order(page, is_for_page=True)
    publish(public)
    service.settle()
    assert {call.args[1] for call in claim.call_args_list} == {page.pk, public.pk}


def test_a_cover_is_the_original_until_its_size_is_there(service, no_scaling):
    cover = make_image("cover.jpg")
    heic = make_image("cover.heic", "HEIF")
    broken = make_image("broken.jpg")
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert get_cover_image_url(cover) == cover.file.url
        assert get_cover_image_url(heic) == ""
        get_cover_image_url(broken)
    broken.file.storage.delete(broken.file.name)
    service.settle()
    assert "webp" in get_cover_image_url(cover) and "webp" in get_cover_image_url(heic)
    assert get_cover_image_url(broken) == "", "a broken cover counts as none"
    assert not is_waiting(cover)


def test_the_cover_of_a_heic_is_the_preview_from_the_cms(service):
    heic = make_image("cover.heic", "HEIF")
    small = heic.get_rendition("max-165x165")
    assert get_cover_image_url(heic) == small.url


def test_the_poster_of_a_player_waits_as_well(service, publish, rf):
    cover = make_image("cover.jpg")
    post = publish(make_image())
    assert post.get_cover_image_poster_url(request=None, blog=None) == ""
    post.cover_image = cover
    assert post.get_cover_image_poster_url(request=rf.get("/"), blog=None) == f"http://testserver{cover.file.url}"


def test_many_visitors_order_a_size_once(service, django_assert_num_queries):
    image = make_image()
    assert get_rendition_or_none(image, "width-760|format-webp") is None
    with django_assert_num_queries(1):
        assert get_rendition_or_none(image, "width-760|format-webp") is None
    assert ConversionJob.objects.count() == 1


def test_a_page_without_a_repository_orders_all_sizes_at_once(service, no_scaling):
    from cast.blocks import get_or_create_renditions

    image = make_image()
    assert get_or_create_renditions(image, "gallery") == {}
    assert set(ConversionJob.objects.get().filter_specs) == needed(image) | {ADMIN_THUMBNAIL}


def test_a_page_appears_even_if_nothing_can_be_ordered(service, no_scaling, mocker, caplog):
    from cast.blocks import get_or_create_renditions

    mocker.patch("cast.image_conversion.order_renditions", side_effect=DatabaseError("database is locked"))
    assert get_or_create_renditions(make_image(), "gallery") == {}
    assert "Could not order the renditions" in caplog.text


def test_a_rolled_back_order_is_forgotten(service):
    with pytest.raises(ZeroDivisionError), transaction.atomic():
        order_renditions(make_image(), ["width-10"])
        1 / 0  # noqa: B018
    assert not ConversionJob.objects.exists() and not service.tasks.results


# What editors see


def test_the_form_of_an_image_tells_the_state(service, superuser):
    image, heic = make_image(), make_image("IMG_1.heic", "HEIF")
    address = reverse("wagtailimages:edit", args=[image.pk])
    assert "still being created" not in superuser.get(address).content.decode()
    order(image)
    order(heic)
    assert "Until then they see the uploaded image." in superuser.get(address).content.decode()
    assert "a gray area" in get_state_text(heic)
    assert str(get_job(image)) == f"image {image.pk}"


def test_the_page_after_posting_photos_counts_the_states(service, publish, superuser):
    images = [make_image(f"{number}.jpg") for number in range(4)]
    service.machines_are_on = False
    post = publish(*images)
    address = reverse("cast-photos:done", args=[post.pk])
    assert "4 photos are waiting for conversion" in superuser.get(address).content.decode()

    first, second, third, _ = ConversionJob.objects.order_by("pk")
    first.delete()
    ConversionJob.objects.filter(pk=second.pk).update(state=State.RUNNING)
    ConversionJob.objects.filter(pk=third.pk).update(state=State.FAILED, error_code="bad_input")
    html = superuser.get(address).content.decode()
    for text in ("1 photo is ready", "1 photo is being converted", "1 photo could not be converted", "is damaged"):
        assert text in html
    assert "1 photo is waiting" in html


# Commands and newsletters


def test_sync_renditions_retires_old_thumbnails_only_when_the_new_ones_are_there(service, publish, settings):
    image = make_image()
    settings.CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB = False
    publish(image)
    service.settle()
    settings.CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB = True
    old = stored(image) - needed(image)
    old = {spec for spec in old if not spec.startswith("max-")}
    assert old

    out = StringIO()
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command("sync_renditions", stdout=out)
    assert "creates the renditions of 1 image(s)" in out.getvalue()
    assert stored(image) >= old
    service.settle()
    call_command("sync_renditions", stdout=StringIO())
    assert stored(image) >= needed(image) and not stored(image) & old


def test_a_newsletter_waits_for_its_images(service, publish, mocker, settings):
    from cast.models import NewsletterSettings
    from cast.newsletter import sending
    from cast.newsletter.sending import NewsletterError
    from cast.newsletter.tasks import send_newsletter_issue

    settings.CAST_NEWSLETTER_TASK_BACKEND = "service"
    send = mocker.patch("cast.newsletter.tasks.send_issue")
    site = mocker.patch.object(sending, "_audience_site")
    site.return_value.settings.content = NewsletterSettings.Content.FULL
    service.machines_are_on = False
    post = publish(make_image())
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)

    assert sending.waits_for_images(issue.pk) is True
    service.tasks.results = []
    send_newsletter_issue.func(issue.pk)
    assert not send.called and service.tasks.results[-1].task.run_after > timezone.now()

    settings.CAST_NEWSLETTER_TASK_BACKEND = "default"  # it cannot send later
    send_newsletter_issue.func(issue.pk)
    assert send.call_count == 1

    site.return_value.settings.content = NewsletterSettings.Content.TEASER
    assert sending.waits_for_images(issue.pk) is False
    site.side_effect = NewsletterError("closed")
    assert sending.waits_for_images(issue.pk) is False
    NewsletterIssue.objects.update(created=timezone.now() - timedelta(days=1))
    send_newsletter_issue.func(issue.pk)
    assert send.call_count == 2


def test_a_rendition_knows_its_size(service):
    image = make_image(size=(300, 200))
    order(image, "width-150|format-webp")
    service.settle()
    rendition = image.renditions.get(filter_spec="width-150|format-webp")
    assert (rendition.width, rendition.height) == (150, 100)
    assert PillowImage.open(BytesIO(rendition.file.read())).format == "WEBP"


def test_sync_renditions_leaves_the_rest_to_the_site(service, publish):
    image = make_image("old.gif", "GIF")
    publish(image)
    image.renditions.all().delete()
    out = StringIO()
    call_command("sync_renditions", stdout=out)
    assert "conversion service" not in out.getvalue()
    assert stored(image) == needed(image) and service.requests == []
