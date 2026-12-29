"""From the upload to the version for visitors: states, lost workers and late results."""

from datetime import timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cast import video_tasks
from cast.media_derivation import save_video_with_derivations
from cast.media_probe import media_probe_budget, media_probe_budget_active
from cast.models import Video, VideoRendition
from cast.models.video_rendition import STALE_AFTER
from cast.video_conversion import ConversionError, Converted
from cast.video_tasks import cancel_conversion, convert_video, queue_conversion
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db

Status = VideoRendition.Status
CONVERTER = f"{__name__}.StandIn"
DUMMY = "django_tasks.backends.dummy.DummyBackend"


class StandIn:
    """Converts without ffmpeg. A test can replace what happens inside."""

    jobs: list = []
    during = staticmethod(lambda job: None)

    def convert(self, job):
        self.jobs.append(job)
        self.during(job)
        path = job.workdir / "web.mp4"
        path.write_bytes(b"converted " + Path(job.source).read_bytes())
        return Converted(path, 1920, 1080, 10.0)


@pytest.fixture(autouse=True)
def media(settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    monkeypatch.setattr(StandIn, "jobs", [])
    monkeypatch.setattr(StandIn, "during", staticmethod(lambda job: None))


@pytest.fixture
def worker(settings):
    """A backend that keeps the tasks until the test runs them, like a database worker does."""
    settings.TASKS = {**settings.TASKS, "worker": {"BACKEND": DUMMY, "ENQUEUE_ON_COMMIT": False}}
    settings.CAST_VIDEO_TASK_BACKEND = "worker"
    settings.CAST_VIDEO_CONVERTER = CONVERTER
    backend = convert_video.using(backend="worker").get_backend()

    def run(later=False):
        """Run what is due, or only the tasks that look after an attempt later on."""
        due = [result for result in backend.results if (result.task.run_after is not None) is later]
        backend.results = [result for result in backend.results if result not in due]
        for result in due:
            result.task.func(*result.args, **result.kwargs)
        return len(due)

    return SimpleNamespace(run=run, backend=backend)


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


def fail_with(monkeypatch, error):
    def during(job):
        raise error

    monkeypatch.setattr(StandIn, "during", staticmethod(during))


def test_without_the_setting_nothing_changes(user, settings, commit, django_assert_num_queries, mocker):
    mocker.patch("cast.media_derivation.validate_video_upload")
    video = Video(user=user, title="Beach", original=ContentFile(b"first", "beach.mov"))
    video.calc_poster = False
    with commit():
        save_video_with_derivations(video)
    assert not VideoRendition.objects.exists()
    with django_assert_num_queries(0):
        assert (video.playable().url, video.playable().mime_type) == (video.original.url, "video/quicktime")
        assert queue_conversion(video) is False


def test_an_upload_is_queued_behind_mails_and_images(user, worker, commit, mocker):
    mocker.patch("cast.media_derivation.validate_video_upload")
    video = Video(user=user, title="Beach", original=ContentFile(b"first", "beach.mov"))
    video.calc_poster = False
    with commit():
        save_video_with_derivations(video)
        assert worker.backend.results == []  # not before the commit
    [result] = worker.backend.results
    assert result.task.priority == -20
    assert rendition_of(video).status == Status.QUEUED

    video.title = "Another title"
    with commit():
        save_video_with_derivations(video)
        save_video_with_derivations(video, update_fields=["title"])
    assert len(worker.backend.results) == 1


def test_the_converted_version_takes_the_place_of_the_original(worker, upload, settings):
    video = upload()
    original = video.original.name
    assert fresh(video).playable().url == video.original.url

    worker.run()

    rendition = rendition_of(video)
    assert (rendition.status, rendition.attempts, rendition.error_code) == (Status.SUCCEEDED, 1, "")
    assert (rendition.width, rendition.height, rendition.duration) == (1920, 1080, 10.0)
    assert rendition.started_at and rendition.completed_at
    assert (fresh(video).playable().url, fresh(video).playable().mime_type) == (rendition.file.url, "video/mp4")
    assert "IMG" not in rendition.file.name  # nobody can guess the original
    [job] = StandIn.jobs
    assert (job.target.long_edge, job.target.max_fps, job.time_limit) == (1920, 30, 14400)
    assert not job.workdir.exists()
    # The original stays as it was.
    video = fresh(video)
    assert video.original.name == original and video.original.read() == b"first"

    assert worker.run(later=True) == 1  # looks after the attempt and finds nothing to do
    assert rendition_of(video).status == Status.SUCCEEDED and len(StandIn.jobs) == 1


def test_a_new_original_replaces_the_converted_version(worker, upload, commit, settings):
    video = upload()
    worker.run()
    replace_original(video, commit)

    assert stored_files(settings) == []  # the old version is gone
    assert fresh(video).playable().url == video.original.url
    worker.run()
    assert rendition_of(video).file.read() == b"converted second"
    assert len(stored_files(settings)) == 1


@pytest.mark.parametrize("through_the_cms", [True, False], ids=["cms", "plain-save"])
def test_a_late_result_never_replaces_a_newer_one(worker, upload, commit, settings, monkeypatch, through_the_cms):
    video = upload()
    seen = []

    def during(job):
        if not seen:
            seen.append(job)
            changed = fresh(video)
            if through_the_cms:
                replace_original(changed, commit)
                assert job.alive() is False
            else:
                changed.original = ContentFile(b"second", "IMG_2.mov")
                changed.save(poster=False)

    monkeypatch.setattr(StandIn, "during", staticmethod(during))
    with commit():
        worker.run()
    assert stored_files(settings) == []
    assert rendition_of(video).status == Status.QUEUED

    worker.run()
    assert rendition_of(video).file.read() == b"converted second"
    assert len(stored_files(settings)) == 1


def test_a_result_for_a_changed_row_is_thrown_away(worker, upload, settings, mocker):
    """The attempt lost its right between the last sign of life and the commit."""
    video = upload()
    mocker.patch.object(video_tasks, "_is_wanted", return_value=True)
    mocker.patch.object(StandIn, "during", staticmethod(lambda job: cancel_conversion(video)))
    worker.run()
    assert rendition_of(video).status == Status.CANCELED
    assert stored_files(settings) == []


def test_a_deleted_video_ends_its_conversion(worker, upload, settings, monkeypatch):
    upload()
    monkeypatch.setattr(StandIn, "during", staticmethod(lambda job: Video.objects.all().delete()))
    worker.run()
    assert not VideoRendition.objects.exists() and stored_files(settings) == []


def test_a_dead_worker_does_not_block_the_video(worker, upload, commit, settings):
    video = upload()
    [task] = worker.backend.results
    worker.backend.results = []
    # The worker began, queued the task that looks after it and died.
    began = timezone.now() - STALE_AFTER + timedelta(minutes=1)
    VideoRendition.objects.update(status=Status.RUNNING, attempts=1, started_at=began, heartbeat_at=began)
    leftover = Path(settings.FILE_UPLOAD_TEMP_DIR) / f"cast-video-{rendition_of(video).attempt_id}"
    leftover.mkdir()

    task.task.func(*task.args)  # there may still be life
    assert rendition_of(video).status == Status.RUNNING and StandIn.jobs == []
    [again] = worker.backend.results
    assert again.task.run_after == began + STALE_AFTER

    VideoRendition.objects.update(heartbeat_at=timezone.now() - STALE_AFTER)
    assert rendition_of(video).is_stale and not rendition_of(video).is_active
    with commit():
        worker.run(later=True)
    assert rendition_of(video).status == Status.QUEUED and not leftover.exists()
    worker.run()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.attempts) == (Status.SUCCEEDED, 2)


@pytest.mark.parametrize("error", [ConversionError("converter_crashed", retry=True), OSError("disk full")])
def test_a_passing_error_gets_a_second_attempt(worker, upload, commit, monkeypatch, error):
    video = upload()
    fail_with(monkeypatch, error)
    with commit():
        worker.run()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.attempts) == (Status.QUEUED, 1)

    if isinstance(error, ConversionError):
        worker.run()
    else:
        with pytest.raises(OSError):  # the task fails, so that monitoring sees it
            worker.run()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.attempts) == (Status.FAILED, 2)
    assert rendition.completed_at and "administrator" in rendition.error_text
    assert fresh(video).playable().url == video.original.url


@pytest.mark.parametrize("code", ["not_a_video", "hdr_unsupported", "bad_result", "timeout"])
def test_a_lasting_error_ends_the_conversion(worker, upload, monkeypatch, code):
    video = upload()
    fail_with(monkeypatch, ConversionError(code))
    worker.run()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.attempts, rendition.error_code) == (Status.FAILED, 1, code)
    assert rendition.error_text and "administrator" not in rendition.error_text


def test_a_missing_original_is_named(worker, upload):
    video = upload()
    video.original.storage.delete(video.original.name)
    worker.run()
    assert rendition_of(video).error_code == "source_missing"


def test_a_crash_after_the_cancellation_starts_nothing(worker, upload, commit, monkeypatch):
    video = upload()

    def during(job):
        cancel_conversion(video)
        raise ConversionError("converter_crashed", retry=True)

    monkeypatch.setattr(StandIn, "during", staticmethod(during))
    with commit():
        worker.run()
    assert rendition_of(video).status == Status.CANCELED
    assert worker.run() == 0


def test_a_backend_without_priorities_gets_none(worker, upload, mocker):
    mocker.patch.object(type(worker.backend), "supports_priority", False, create=True)
    upload()
    [result] = worker.backend.results
    assert result.task.priority == 0


def test_a_stopped_worker_leaves_the_video_to_the_next_one(worker, upload, commit, monkeypatch):
    video = upload()
    fail_with(monkeypatch, SystemExit(1))
    with commit(), pytest.raises(SystemExit):
        worker.run()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.error_code) == (Status.QUEUED, "interrupted")


def test_a_failed_repetition_keeps_the_version_that_exists(worker, upload, commit, monkeypatch, settings):
    video = upload()
    worker.run()
    before = fresh(video).playable()
    with commit():
        queue_conversion(video, again=True)
    fail_with(monkeypatch, ConversionError("timeout"))
    worker.run()
    assert rendition_of(video).status == Status.FAILED
    assert fresh(video).playable() == before and len(stored_files(settings)) == 1


def test_a_repetition_deletes_the_old_version_after_the_commit(worker, upload, commit, settings):
    video = upload()
    worker.run()
    [before] = stored_files(settings)
    with commit():
        queue_conversion(video, again=True)
    with commit():
        worker.run()
        assert before in stored_files(settings)
    [after] = stored_files(settings)
    assert after != before


def test_a_storage_that_cannot_delete_does_not_disturb(worker, upload, commit, mocker, caplog):
    video = upload()
    worker.run()
    mocker.patch.object(VideoRendition().file.storage, "delete", side_effect=OSError)
    replace_original(video, commit)
    assert "media_stale finds it" in caplog.text


def test_an_unreachable_queue_does_not_break_the_upload(worker, upload, mocker):
    mocker.patch.object(worker.backend, "enqueue", side_effect=RuntimeError)
    video = upload()
    rendition = rendition_of(video)
    assert (rendition.status, rendition.error_code) == (Status.FAILED, "not_queued")


def test_a_conversion_goes_on_when_nobody_can_look_after_it(worker, upload, mocker, caplog):
    video = upload()
    mocker.patch.object(video_tasks, "_enqueue", side_effect=RuntimeError)
    worker.run()
    assert rendition_of(video).status == Status.SUCCEEDED
    assert "Nobody will look after" in caplog.text


def test_a_locked_database_does_not_end_a_conversion(worker, upload, mocker):
    video = upload()
    worker.backend.results = []
    mocker.patch.object(video_tasks, "_running", side_effect=DatabaseError)
    assert video_tasks._is_wanted(rendition_of(video)) is True


def test_a_task_from_before_the_setting_was_removed(worker, upload, settings):
    video = upload()
    settings.CAST_VIDEO_CONVERTER = ""
    worker.run()
    assert rendition_of(video).status == Status.CANCELED and StandIn.jobs == []


def test_an_immediate_backend_converts_within_the_request(worker, upload, settings):
    settings.CAST_VIDEO_TASK_BACKEND = "default"
    assert rendition_of(upload()).status == Status.SUCCEEDED


def test_the_budget_of_the_upload_does_not_stop_an_immediate_conversion(worker, upload, settings, monkeypatch):
    settings.CAST_VIDEO_TASK_BACKEND = "default"
    budgets = []
    monkeypatch.setattr(StandIn, "during", staticmethod(lambda job: budgets.append(media_probe_budget_active())))
    with media_probe_budget(30):
        upload()
        assert media_probe_budget_active()
    assert budgets == [False]


def test_page_caches_notice_a_conversion_without_a_result(worker, upload, monkeypatch, mocker):
    canceled, failed = upload(), upload()
    claim = mocker.patch.object(video_tasks, "claim_row_write", wraps=video_tasks.claim_row_write)
    assert cancel_conversion(canceled) is True
    assert [call.args for call in claim.call_args_list] == [(Video, canceled.pk)]
    claim.reset_mock()
    fail_with(monkeypatch, ConversionError("timeout"))
    worker.run()
    assert rendition_of(failed).status == Status.FAILED
    assert (Video, failed.pk) in [call.args for call in claim.call_args_list][:1]


def test_a_video_without_a_file_is_left_alone(worker, user):
    video = Video.objects.create(user=user, title="Empty")
    assert queue_conversion(video) is False
    call_command("convert_videos", stdout=StringIO())
    assert not VideoRendition.objects.exists()


def test_a_storage_with_addresses_hands_over_the_address(worker, upload, mocker):
    video = upload()
    mocker.patch.object(video.original.storage, "url", return_value="https://media.example.com/a.mov")
    fail = mocker.patch.object(StandIn, "convert", side_effect=ConversionError("timeout"))
    worker.run()
    [job] = fail.call_args.args
    assert job.source == "https://media.example.com/a.mov"


# The command


def convert_videos(*arguments):
    out = StringIO()
    call_command("convert_videos", *arguments, stdout=out)
    return out.getvalue().strip()


def test_the_command_converts_old_videos_and_picks_up_lost_ones(worker, user, commit, settings, upload):
    settings.CAST_VIDEO_CONVERTER = ""
    video = upload()
    settings.CAST_VIDEO_CONVERTER = CONVERTER
    with commit():
        assert convert_videos() == "queued=1"
    worker.backend.results = []  # the task gets lost
    with commit():
        assert convert_videos() == "queued=1"
    worker.run()
    assert rendition_of(video).status == Status.SUCCEEDED
    assert convert_videos() == "queued=0"

    settings.CAST_VIDEO_LONG_EDGE = 1280
    with commit():
        assert convert_videos() == "queued=1"
    worker.run()
    assert rendition_of(video).target == {"long_edge": 1280, "max_fps": 30}


@pytest.mark.parametrize(
    "state, plain, with_failed",
    [
        ({"status": Status.FAILED}, 0, 1),
        ({"status": Status.CANCELED}, 0, 0),
        ({"status": Status.RUNNING, "heartbeat_at": timezone.now()}, 0, 0),
        ({"status": Status.RUNNING, "heartbeat_at": timezone.now() - 2 * STALE_AFTER}, 1, 1),
    ],
    ids=["failed", "canceled", "running", "stale"],
)
def test_the_command_respects_the_state(worker, upload, state, plain, with_failed):
    upload()
    if state.get("heartbeat_at") and plain == 0:
        state = {**state, "heartbeat_at": timezone.now()}
    VideoRendition.objects.update(**state)
    assert convert_videos() == f"queued={plain}"
    VideoRendition.objects.update(**state)
    assert convert_videos("--retry-failed") == f"queued={with_failed}"


def test_the_command_needs_the_setting():
    with pytest.raises(CommandError, match="CAST_VIDEO_CONVERTER"):
        convert_videos()


# The CMS


def test_the_cms_shows_the_state_and_cancels(worker, upload, admin_client):
    video = upload()
    edit, listing = reverse("castvideo:edit", args=[video.pk]), reverse("castvideo:index")
    assert "Waiting for conversion" in admin_client.get(listing).content.decode()
    page = admin_client.get(edit).content.decode()
    assert "Waiting for conversion" in page and "Cancel the conversion" in page

    address = reverse("castvideo:convert", args=[video.pk])
    assert "already being converted" in follow(admin_client, address, "convert")
    page = follow(admin_client, address, "cancel")
    assert "The conversion was canceled." in page and "Convert again" in page
    assert "already ended" in follow(admin_client, address, "cancel")
    worker.run()
    assert rendition_of(video).status == Status.CANCELED and StandIn.jobs == []


def follow(client, address, action):
    return client.post(address, {"action": action}, follow=True).content.decode()


def test_the_cms_names_the_error_and_converts_again(worker, upload, admin_client, commit, monkeypatch):
    video = upload()
    address = reverse("castvideo:convert", args=[video.pk])
    with monkeypatch.context() as patched:
        fail_with(patched, ConversionError("bad_result"))
        worker.run()
    page = admin_client.get(reverse("castvideo:edit", args=[video.pk])).content.decode()
    assert "Conversion failed" in page and "probably damaged" in page
    assert video.original.url in admin_client.get(reverse("castvideo:index")).content.decode()

    with commit():
        assert "The video will be converted." in follow(admin_client, address, "convert")
    worker.run()
    page = admin_client.get(reverse("castvideo:edit", args=[video.pk])).content.decode()
    assert rendition_of(video).file.url in page and "1920 × 1080" in page


def test_the_cms_offers_to_convert_an_old_video(worker, upload, admin_client, settings):
    settings.CAST_VIDEO_CONVERTER = ""
    video = upload()
    edit = reverse("castvideo:edit", args=[video.pk])
    assert "Version for visitors" not in admin_client.get(edit).content.decode()
    follow(admin_client, reverse("castvideo:convert", args=[video.pk]), "convert")
    assert not VideoRendition.objects.exists()

    settings.CAST_VIDEO_CONVERTER = CONVERTER
    settings.CAST_VIDEO_ORIGINAL_ACCESS = "editors"
    page = admin_client.get(edit).content.decode()
    assert "Not converted yet" in page and "visitors only see the poster" in page


def test_the_cms_says_that_a_conversion_was_interrupted(worker, upload):
    video = upload()
    VideoRendition.objects.update(status=Status.RUNNING, heartbeat_at=timezone.now() - 2 * STALE_AFTER)
    assert "interrupted" in rendition_of(video).state_text
    assert str(rendition_of(video)) == f"{video.pk} web"


def test_only_editors_of_the_video_may_convert(worker, upload, client, admin_client, user):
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
def test_editors_only_hides_the_original_from_every_page_and_feed(worker, film_post, blog, client, settings, status):
    settings.CAST_VIDEO_ORIGINAL_ACCESS = "editors"
    video = film_post()
    if status is None:
        VideoRendition.objects.all().delete()
    elif status == Status.SUCCEEDED:
        worker.run()
    else:
        VideoRendition.objects.update(status=status, heartbeat_at=timezone.now())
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


def test_a_list_loads_the_versions_of_all_videos_at_once(worker, film_post, blog, client, settings):
    def count(address):
        with CaptureQueriesContext(connection) as queries:
            assert client.get(address).status_code == 200
        return len(queries)

    film_post(1)
    client.get(blog.get_url())
    one = count(blog.get_url())
    for number in range(2, 5):
        film_post(number)
    worker.run()
    assert count(blog.get_url()) == one
    settings.CAST_VIDEO_CONVERTER = ""
    assert count(blog.get_url()) == one - 1


@pytest.mark.parametrize("view_name", ["index", "chooser", "chooser_upload"])
def test_the_lists_in_the_cms_load_all_states_at_once(view_name, worker, upload, admin_client):
    def count():
        with CaptureQueriesContext(connection) as queries:
            assert b"Beach" in admin_client.get(reverse(f"castvideo:{view_name}")).content
        return len(queries)

    upload()
    count()
    one = count()
    upload(), upload()
    assert count() == one
