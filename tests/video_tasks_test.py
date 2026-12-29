"""From the upload to the version for visitors: states, lost workers and late results."""

from io import StringIO
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from cast import conversion, video_tasks
from cast.media_derivation import save_video_with_derivations
from cast.models import ConversionJob, Video, VideoRendition
from cast.video_tasks import cancel_conversion, needs_conversion, queue_conversion
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db

Status = VideoRendition.Status


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


@pytest.fixture
def upload(user, commit):
    def create(name="IMG_1.mov", content=b"first"):
        video = Video(user=user, title="Beach", original=ContentFile(content, name))
        video.calc_poster = False
        with commit():
            video.save(poster=False)
            queue_conversion(video)
        return video

    return create


def replace_original(video, commit, content=b"second"):
    video.original = ContentFile(content, "IMG_2.mov")
    with commit():
        video.save(poster=False)
        queue_conversion(video)


def rendition_of(video):
    return VideoRendition.objects.get(video_id=video.pk)


def fresh(video):
    return Video.objects.get(pk=video.pk)


def stored_files(settings):
    return sorted(path.name for path in (Path(settings.MEDIA_ROOT) / "cast_videos/web").glob("*"))


@pytest.fixture
def during_the_download(monkeypatch):
    """Let something happen once while a worker fetches a result."""

    def during(action):
        fetch = conversion.MediahelmClient.fetch

        def fetch_late(self, *arguments):
            fetch(self, *arguments)
            monkeypatch.setattr(conversion.MediahelmClient, "fetch", fetch)
            action()

        monkeypatch.setattr(conversion.MediahelmClient, "fetch", fetch_late)

    return during


def test_without_the_service_nothing_changes(user, commit, django_assert_num_queries, mocker):
    mocker.patch("cast.media_derivation.validate_video_upload")
    video = Video(user=user, title="Beach", original=ContentFile(b"first", "beach.mov"))
    video.calc_poster = False
    with commit():
        save_video_with_derivations(video)
    assert not VideoRendition.objects.exists() and not ConversionJob.objects.exists()
    with django_assert_num_queries(0):
        assert (video.playable().url, video.playable().mime_type) == (video.original.url, "video/quicktime")
        assert queue_conversion(video) is False


def test_the_converted_version_takes_the_place_of_the_original(service, user, commit, settings, mocker):
    mocker.patch("cast.media_derivation.validate_video_upload")
    video = Video(user=user, title="Beach", original=ContentFile(b"first", "IMG_1.mov"))
    video.calc_poster = False
    with commit():
        save_video_with_derivations(video)
    assert fresh(video).playable().url == video.original.url
    service.settle()

    video, rendition = fresh(video), rendition_of(video)
    assert (rendition.status, rendition.width, rendition.height) == (Status.SUCCEEDED, 1920, 1080)
    assert rendition.started_at is None and rendition.completed_at is not None
    assert (video.playable().url, video.playable().mime_type) == (rendition.file.url, "video/mp4")
    assert rendition.file.read() == b"converted first" and video.original.read() == b"first"
    assert "IMG_1" not in rendition.file.name and stored_files(settings) == [Path(rendition.file.name).name]
    [body] = service.bodies
    assert body == {"long_edge": 1920, "max_fps": 30}
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_a_video_shows_that_it_is_being_converted(service, upload):
    service.machines_are_on = False
    video = upload()
    service.run()
    service.run()
    [job] = service.jobs.values()
    job["state"] = "running"
    service.run()
    rendition = rendition_of(video)
    assert rendition.status == Status.RUNNING and rendition.started_at is not None
    job["state"] = "queued"  # that machine was switched off
    service.run()
    rendition = rendition_of(video)
    assert rendition.status == Status.QUEUED and rendition.started_at is None


def test_photos_and_videos_share_one_task(service, upload):
    from tests.conversion_test import make_image, order, stored

    image = make_image()
    upload()
    order(image)
    service.settle()
    assert stored(image) and VideoRendition.objects.get().status == Status.SUCCEEDED
    posted = [path for method, path in service.requests if method == "PUT"]
    assert len(posted) == 2


def test_a_new_original_replaces_the_converted_version(service, upload, commit, settings):
    video = upload()
    service.settle()
    video = fresh(video)
    replace_original(video, commit)
    assert stored_files(settings) == []
    service.settle()
    assert rendition_of(video).file.read() == b"converted second"
    assert len(stored_files(settings)) == 1


@pytest.mark.parametrize("through_the_cms", [True, False], ids=["cms", "plain-save"])
def test_a_late_result_never_replaces_a_newer_one(
    service, upload, commit, settings, during_the_download, through_the_cms
):
    video = upload()

    def change():
        changed = fresh(video)
        if through_the_cms:
            replace_original(changed, commit)
        else:
            changed.original = ContentFile(b"second", "IMG_2.mov")
            changed.save(poster=False)

    during_the_download(change)
    service.settle()
    assert rendition_of(video).file.read() == b"converted second"
    assert len(stored_files(settings)) == 1 and service.jobs == {}


def test_a_deleted_video_ends_its_conversion(service, upload, settings, during_the_download):
    upload()
    during_the_download(lambda: Video.objects.all().delete())
    service.settle()
    assert not VideoRendition.objects.exists() and stored_files(settings) == []
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_a_cancellation_during_the_download_wins(service, upload, settings, during_the_download):
    video = upload()
    during_the_download(lambda: cancel_conversion(video))
    service.settle()
    assert rendition_of(video).status == Status.CANCELED
    assert stored_files(settings) == [] and service.jobs == {}


def test_a_worker_that_comes_too_late_stores_nothing(service, upload, settings, during_the_download):
    """Another one has stored the result and deleted the job while the first one still fetched it."""
    video = upload()

    def overtake():
        service.wake()
        service.settle()
        assert not ConversionJob.objects.exists()

    during_the_download(overtake)
    service.settle()
    rendition = rendition_of(video)
    assert rendition.status == Status.SUCCEEDED
    assert stored_files(settings) == [Path(rendition.file.name).name]


def test_a_canceled_conversion_does_not_fail_afterwards(service, upload, monkeypatch):
    video = upload()
    service.failure = {"code": "bad_input", "retry": False}
    service.run()
    look = conversion.MediahelmClient.look

    def cancel_and_look(self, job_id):
        cancel_conversion(video)
        return look(self, job_id)

    monkeypatch.setattr(conversion.MediahelmClient, "look", cancel_and_look)
    service.settle()
    assert rendition_of(video).status == Status.CANCELED and service.jobs == {}


def test_a_slow_storage_is_no_crash(service, upload, commit, settings, mocker):
    """While one worker stores the result, the next run comes by, even after the time in which workers answer."""
    video = upload()
    save = FileSystemStorage.save
    runs = []

    def save_slowly(self, name, content, **kwargs):
        if name.startswith("cast_videos/web") and len(runs) < 2:
            runs.append(name)
            service.wake()  # so much time has passed that the claim of the first worker has ended
            position = content.tell()
            service.run()
            content.seek(position)
        return save(self, name, content, **kwargs)

    mocker.patch.object(FileSystemStorage, "save", save_slowly)
    service.settle()
    rendition = rendition_of(video)
    assert len(runs) == 2, "two workers stored the result"
    assert (rendition.status, rendition.error_code) == (Status.SUCCEEDED, "")
    assert rendition.file.read() == b"converted first"
    assert stored_files(settings) == [Path(rendition.file.name).name]
    assert len(service.bodies) == 1, "nothing was computed twice"
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_nothing_is_left_of_a_worker_that_died_while_storing(service, upload, settings, mocker):
    video = upload()
    save = FileSystemStorage.save

    def save_a_part_and_die(self, name, content, **kwargs):
        save(self, name, ContentFile(content.read(4)), **kwargs)
        raise SystemExit

    mocker.patch.object(FileSystemStorage, "save", save_a_part_and_die)
    with pytest.raises(SystemExit):
        service.settle()
    mocker.stopall()
    [part] = stored_files(settings)

    service.wake()
    service.settle()
    rendition = rendition_of(video)
    assert rendition.status == Status.SUCCEEDED and part not in rendition.file.name
    assert stored_files(settings) == [Path(rendition.file.name).name]
    assert list(Path(settings.FILE_UPLOAD_TEMP_DIR).glob("tmp*")) == []


def test_a_result_for_a_changed_row_is_thrown_away(service, upload, settings, mocker):
    """The attempt lost its right between the last look and the commit."""
    video = upload()
    claim = video_tasks.claim_row_write

    def claim_late(model, pk, *, using):
        mocker.stopall()
        VideoRendition.objects.update(status=Status.CANCELED)
        claim(model, pk, using=using)

    service.run()
    mocker.patch.object(video_tasks, "claim_row_write", claim_late)
    service.settle()
    assert rendition_of(video).status == Status.CANCELED
    assert stored_files(settings) == [] and service.jobs == {}


@pytest.mark.parametrize("code, text", [("bad_input", "damaged"), ("timeout", "too long"), ("new_code", "")])
def test_a_lasting_error_ends_the_conversion(service, upload, mocker, code, text):
    video = upload()
    claim = mocker.patch.object(video_tasks, "claim_row_write", wraps=video_tasks.claim_row_write)
    service.failure = {"code": code, "retry": False}
    service.settle()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.error_code) == (Status.FAILED, code)
    assert text in rendition.error_text and rendition.error_text
    assert claim.call_args.args == (Video, video.pk), "page caches notice"
    assert service.jobs == {} and not ConversionJob.objects.exists()


def test_a_missing_original_is_named(service, upload):
    video = upload()
    Path(video.original.path).unlink()
    service.settle()
    assert rendition_of(video).error_code == "source_missing" and service.requests == []
    assert not ConversionJob.objects.exists()


def test_a_failed_repetition_keeps_the_version_that_exists(service, upload, commit, settings):
    video = upload()
    service.settle()
    name = rendition_of(video).file.name
    service.failure = {"code": "bad_input", "retry": False}
    with commit():
        queue_conversion(fresh(video), again=True)
    assert fresh(video).playable().url == rendition_of(video).file.url
    service.settle()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.file.name) == (Status.FAILED, name)
    assert stored_files(settings) == [Path(name).name]


def test_a_repetition_deletes_the_old_version_after_the_commit(service, upload, commit, settings):
    video = upload()
    service.settle()
    name = rendition_of(video).file.name
    with commit():
        assert queue_conversion(fresh(video)) is False
        assert queue_conversion(fresh(video), again=True) is True
    service.settle()
    assert rendition_of(video).file.name != name and len(stored_files(settings)) == 1


def test_a_storage_that_cannot_delete_does_not_disturb(service, upload, commit, mocker, caplog):
    video = upload()
    service.settle()
    mocker.patch.object(FileSystemStorage, "delete", side_effect=OSError)
    replace_original(fresh(video), commit)
    service.settle()
    assert rendition_of(video).status == Status.SUCCEEDED and "media_stale finds it" in caplog.text


def test_a_video_without_a_file_is_left_alone(service, user):
    video = Video.objects.create(user=user, title="Empty")
    assert queue_conversion(video) is False
    call_command("convert_videos", stdout=StringIO())
    assert not VideoRendition.objects.exists()


def test_a_file_in_a_bucket_is_read_in_parts(mocker):
    """The file of django-storages has no cheap way to begin in the middle."""
    storage = mocker.MagicMock()
    opened = mocker.MagicMock()
    storage.open.return_value.__enter__.return_value = opened
    with conversion._open_at(storage, "a.mov", 7) as source:
        assert source is opened.obj.get.return_value["Body"]
    opened.obj.get.assert_called_once_with(Range="bytes=7-")
    assert not opened.seek.called and source.close.called


# The command


def convert_videos(*arguments):
    out = StringIO()
    call_command("convert_videos", *arguments, stdout=out)
    return out.getvalue().strip()


def test_the_command_converts_old_videos_and_picks_up_lost_ones(service, commit, settings, upload):
    settings.CAST_MEDIAHELM_API_BASE = ""
    video = upload()
    settings.CAST_MEDIAHELM_API_BASE = service.url
    with commit():
        assert convert_videos() == "queued=1"
    service.tasks.results = []  # the task gets lost
    with commit():
        assert convert_videos() == "queued=0"
    service.settle()
    assert rendition_of(video).status == Status.SUCCEEDED

    settings.CAST_VIDEO_LONG_EDGE = 1280
    with commit():
        assert convert_videos() == "queued=1"
    service.settle()
    assert rendition_of(video).target == {"long_edge": 1280, "max_fps": 30}

    VideoRendition.objects.update(source_name="cast_videos/older.mov")
    assert needs_conversion(fresh(video)) is True


@pytest.mark.parametrize(
    "status, job_is_lost, plain, with_failed",
    [
        (Status.FAILED, False, 0, 1),
        (Status.CANCELED, False, 0, 0),
        (Status.RUNNING, False, 0, 0),
        (Status.RUNNING, True, 1, 1),
    ],
)
def test_the_command_respects_the_state(service, upload, status, job_is_lost, plain, with_failed):
    upload()
    for arguments, expected in (([], plain), (["--retry-failed"], with_failed)):
        VideoRendition.objects.update(status=status)
        if job_is_lost:
            ConversionJob.objects.all().delete()
        assert convert_videos(*arguments) == f"queued={expected}"


def test_the_command_needs_the_setting():
    with pytest.raises(CommandError, match="CAST_MEDIAHELM_API_BASE"):
        convert_videos()


# The CMS


def test_the_cms_shows_the_state_and_cancels(service, upload, admin_client, commit):
    video = upload()
    edit, listing = reverse("castvideo:edit", args=[video.pk]), reverse("castvideo:index")
    assert "Waiting for conversion" in admin_client.get(listing).content.decode()
    page = admin_client.get(edit).content.decode()
    assert "Waiting for conversion" in page and "Cancel the conversion" in page
    service.machines_are_on = False
    service.settle(2)
    assert len(service.jobs) == 1

    address = reverse("castvideo:convert", args=[video.pk])
    assert "already being converted" in follow(admin_client, address, "convert")
    with commit():
        page = follow(admin_client, address, "cancel")
    assert "The conversion was canceled." in page and "Convert again" in page
    assert "already ended" in follow(admin_client, address, "cancel")
    service.settle()
    assert rendition_of(video).status == Status.CANCELED and service.jobs == {}


def follow(client, address, action):
    return client.post(address, {"action": action}, follow=True).content.decode()


def test_the_cms_names_the_error_and_converts_again(service, upload, admin_client, commit):
    video = upload()
    address = reverse("castvideo:convert", args=[video.pk])
    service.failure = {"code": "bad_input", "retry": False}
    service.settle()
    page = admin_client.get(reverse("castvideo:edit", args=[video.pk])).content.decode()
    assert "Conversion failed" in page and "damaged" in page
    assert video.original.url in admin_client.get(reverse("castvideo:index")).content.decode()

    service.failure = None
    with commit():
        assert "The video will be converted." in follow(admin_client, address, "convert")
    service.settle()
    page = admin_client.get(reverse("castvideo:edit", args=[video.pk])).content.decode()
    assert rendition_of(video).file.url in page and "1920 × 1080" in page
    assert str(rendition_of(video)) == f"{video.pk} web"


def test_the_cms_offers_to_convert_an_old_video(service, upload, admin_client, settings):
    settings.CAST_MEDIAHELM_API_BASE = ""
    video = upload()
    edit = reverse("castvideo:edit", args=[video.pk])
    assert "Version for visitors" not in admin_client.get(edit).content.decode()
    follow(admin_client, reverse("castvideo:convert", args=[video.pk]), "convert")
    assert not VideoRendition.objects.exists()

    settings.CAST_MEDIAHELM_API_BASE = service.url
    settings.CAST_VIDEO_ORIGINAL_ACCESS = "editors"
    page = admin_client.get(edit).content.decode()
    assert "Not converted yet" in page and "visitors only see the poster" in page


def test_only_editors_of_the_video_may_convert(service, upload, client, admin_client, user):
    video = upload()
    address = reverse("castvideo:convert", args=[video.pk])
    assert admin_client.get(address).status_code == 405
    client.login(username=user.username, password=user._password)
    assert client.post(address, {"action": "cancel"}).status_code in (302, 403)
    assert rendition_of(video).status == Status.QUEUED


# What visitors get


@pytest.fixture
def film_post(blog, upload):
    def create(number=1):
        video = upload(name=f"SECRET_{number}.mov")
        body = [{"type": "overview", "value": [{"type": "video", "value": video.pk}]}]
        PostFactory(owner=blog.owner, parent=blog, title=f"Film {number}", slug=f"film-{number}", body=body).save()
        return video

    return create


@pytest.mark.parametrize("status", [None, *Status])
def test_editors_only_hides_the_original_from_every_page_and_feed(service, film_post, blog, client, settings, status):
    settings.CAST_VIDEO_ORIGINAL_ACCESS = "editors"
    video = film_post()
    if status is None:
        VideoRendition.objects.all().delete()
    elif status == Status.SUCCEEDED:
        service.settle()
    else:
        VideoRendition.objects.update(status=status)
    post = blog.get_children().get().specific
    for address in (blog.get_url(), post.get_url(), reverse("cast:latest_entries_feed", args=[blog.slug])):
        content = client.get(address).content.decode()
        assert "SECRET" not in content
        if status == Status.SUCCEEDED:
            assert rendition_of(video).file.url in content
        elif status in VideoRendition.ACTIVE_STATUSES:
            assert "The video will be here soon." in content
        else:
            assert "This video cannot be played." in content


def test_a_list_loads_the_versions_of_all_videos_at_once(service, film_post, blog, client, settings):
    def count(address):
        with CaptureQueriesContext(connection) as queries:
            assert client.get(address).status_code == 200
        return len(queries)

    film_post(1)
    client.get(blog.get_url())
    one = count(blog.get_url())
    for number in range(2, 5):
        film_post(number)
    service.settle()
    assert count(blog.get_url()) == one
    settings.CAST_MEDIAHELM_API_BASE = ""
    assert count(blog.get_url()) == one - 1


@pytest.mark.parametrize("view_name", ["index", "chooser", "chooser_upload"])
def test_the_lists_in_the_cms_load_all_states_at_once(view_name, service, upload, admin_client):
    def count():
        with CaptureQueriesContext(connection) as queries:
            assert b"Beach" in admin_client.get(reverse(f"castvideo:{view_name}")).content
        return len(queries)

    upload()
    count()
    one = count()
    upload(), upload()
    assert count() == one
