from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.urls import reverse

from cast.file_replacement import FileFieldReplacementGuard
from cast.media_ingest import MediaProbeFailed
from cast.models import Video


class TestPostWithVideoDetail:
    pytestmark = pytest.mark.django_db

    def test_get_post_with_video_detail(self, client, post_with_video):
        video = post_with_video.videos.first()
        detail_url = post_with_video.get_url()

        r = client.get(detail_url)
        assert r.status_code == 200

        content = r.content.decode("utf-8")
        assert "html" in content

        # make sure video is included in rendered video block
        assert "block-video" in content
        assert video.filename in content


def get_endpoint_urls_without_args():
    urls = {}
    view_names = ["index", "add", "chooser", "chooser_upload"]
    for view_name in view_names:
        urls[view_name] = reverse(f"castvideo:{view_name}")
    return urls


def get_endpoint_urls_with_args(video):
    urls = {}
    view_names = ["edit", "delete", "chosen"]
    for view_name in view_names:
        urls[view_name] = reverse(f"castvideo:{view_name}", args=(video.id,))
    return urls


class VideoUrls:
    def __init__(self, video):
        self.video = video
        self.urls = get_endpoint_urls_without_args()
        self.urls.update(get_endpoint_urls_with_args(video))

    def __getattr__(self, item):
        return self.urls[item]


@pytest.fixture
def video_urls(video):
    return VideoUrls(video)


class TestAllVideoEndpoints:
    pytestmark = pytest.mark.django_db

    def test_get_all_not_authenticated(self, client, video_urls):
        for view_name, url in video_urls.urls.items():
            r = client.get(url)

            # redirect to login
            assert r.status_code == 302
            login_url = reverse("wagtailadmin_login")
            assert login_url in r.url

    def test_get_all_authenticated(self, admin_client, video_urls):
        for view_name, url in video_urls.urls.items():
            r = admin_client.get(url)

            # assert we are not redirected to login
            assert r.status_code == 200


class TestVideoIndex:
    pytestmark = pytest.mark.django_db

    def test_get_index(self, admin_client, video_urls):
        r = admin_client.get(video_urls.index)

        assert r.status_code == 200
        content = r.content.decode("utf-8")

        # make sure it's the media results page
        assert "html" in content
        assert "media-results" in content

        # make sure video_urls.video is included in results
        assert video_urls.video.title in content
        assert f'<a href="{video_urls.video.original.url}" class="nolink">{video_urls.video.filename}</a>' in content

    def test_get_index_ajax(self, admin_client, video_urls):
        headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        r = admin_client.get(video_urls.index, **headers)

        assert r.status_code == 200
        content = r.content.decode("utf-8")

        # make sure it's the media results page
        assert "table" in content
        assert "listing" in content

        # make sure video_urls.video is included in results
        assert video_urls.video.title in content

    def test_get_index_with_search(self, admin_client, video_urls):
        r = admin_client.get(video_urls.index, {"q": video_urls.video.title})

        assert r.status_code == 200
        content = r.content.decode("utf-8")

        # make sure it's the media results page
        assert "html" in content
        assert "media-results" in content

        # make sure video_urls.video is included in results
        assert video_urls.video.title in content

    def test_get_index_with_search_invalid(self, admin_client, video_urls):
        r = admin_client.get(video_urls.index, {"q": " "})

        assert r.status_code == 200
        content = r.content.decode("utf-8")

        # make sure it's the media results page
        assert "html" in content
        assert "media-results" in content

        # make sure video_urls.video is included in results
        print(content)
        assert video_urls.video.title in content

    def test_get_index_with_empty_normalized_search(self, admin_client, video_urls):
        r = admin_client.get(video_urls.index, {"q": "---\x00"})

        assert r.status_code == 200
        assert r.context["query_string"] is None
        assert r.context["is_searching"] is False
        assert video_urls.video in r.context["videos"]

    def test_get_index_with_pagination(self, admin_client, user):
        video_models = []
        for i in range(1, 3):
            video = Video(user=user, title=f"video {i}")
            video.save()
            video_models.append(video)
        index_url = reverse("castvideo:index")
        with patch("cast.views.media.MENU_ITEM_PAGINATION", return_value=1):
            r = admin_client.get(index_url, {"p": "1"})
        videos = r.context["videos"]

        # make sure we got last video from first page
        assert len(videos) == 1
        assert videos[0] == video_models[-1]

        with patch("cast.views.media.MENU_ITEM_PAGINATION", return_value=1):
            r = admin_client.get(index_url, {"p": "2"})
        videos = r.context["videos"]

        # make sure we got first video from last page
        assert len(videos) == 1
        assert videos[0] == video_models[0]


class TestVideoAdd:
    pytestmark = pytest.mark.django_db

    def test_get_add_video(self, admin_client, video_urls):
        r = admin_client.get(video_urls.add)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert "Uploading…" in content

    def test_post_add_video_invalid_form(self, admin_client):
        add_url = reverse("castvideo:add")

        post_data = {
            "title": "foobar",
            "tags": "foo,bar,baz",
        }
        r = admin_client.post(add_url, post_data)

        # make sure we dont get redirected to index
        assert r.status_code == 200

        # make sure we didn't create a video
        Video.objects.first() is None

    def test_post_add_video_refuses_concurrent_upload(self, admin_client, admin_user, minimal_mp4):
        key = f"cast:editor-media-upload:{admin_user.pk}"
        cache.set(key, "other", timeout=60)
        try:
            response = admin_client.post(
                reverse("castvideo:add"),
                {"title": "Locked video", "original": minimal_mp4},
            )
        finally:
            cache.delete(key)

        assert response.status_code == 200
        assert response.context["form"].non_field_errors() == ["Another audio or video upload is already in progress."]
        assert "Another audio or video upload is already in progress." in response.content.decode()
        assert not Video.objects.filter(title="Locked video").exists()

    def test_post_add_video(self, admin_client, minimal_mp4):
        add_url = reverse("castvideo:add")

        post_data = {
            "title": "foobar",
            "tags": "foo,bar,baz",
            "original": minimal_mp4,
        }
        r = admin_client.post(add_url, post_data)

        # make sure we get redirected to index
        assert r.status_code == 302
        assert r.url == reverse("castvideo:index")

        # make sure field were saved correctly
        video = Video.objects.first()
        assert video.title == post_data["title"]

        actual_tags = {t.name for t in video.tags.all()}
        expected_tags = set(post_data["tags"].split(","))
        assert actual_tags == expected_tags


class TestVideoEdit:
    pytestmark = pytest.mark.django_db

    def test_get_edit_video(self, admin_client, video_urls):
        r = admin_client.get(video_urls.edit)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert r.context["filesize"] == video_urls.video.original.size
        assert "The file could not be found" not in content

    def test_get_edit_video_without_original(self, admin_client, video_without_original):
        video = video_without_original
        edit_url = reverse("castvideo:edit", args=(video.id,))
        r = admin_client.get(edit_url)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert "The file could not be found" in content

    def test_get_edit_video_with_original_no_filesize(self, settings, admin_client, video_without_file):
        settings.DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"
        video = video_without_file
        edit_url = reverse("castvideo:edit", args=(video.id,))
        r = admin_client.get(edit_url)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert "The file could not be found" in content

    def test_post_edit_video_invalid_form(self, admin_client, video_urls):
        post_data = {"foo": "bar"}  # must not be empty because of if request.POST claus
        r = admin_client.post(video_urls.edit, post_data)

        # make sure we dont get redirected to index
        assert r.status_code == 200

    def test_post_edit_video_title(self, admin_client, admin_user, video_urls, django_capture_on_commit_callbacks):
        video = video_urls.video
        old_name = video.original.name
        key = f"cast:editor-media-upload:{admin_user.pk}"
        cache.set(key, "other", timeout=60)
        post_data = {
            "title": "changed title",
        }
        try:
            with django_capture_on_commit_callbacks(execute=False) as callbacks:
                r = admin_client.post(video_urls.edit, post_data)
        finally:
            cache.delete(key)

        # make sure we get redirected to index
        assert r.status_code == 302
        assert r.url == video_urls.index

        # make sure title was changes
        video.refresh_from_db()
        assert video.title == post_data["title"]
        assert video.original.name == old_name
        for callback in callbacks:
            callback()
        assert video.original.storage.exists(old_name)

    def test_post_edit_video_refuses_concurrent_upload(self, admin_client, admin_user, video_urls, minimal_mp4):
        old_name = video_urls.video.original.name
        key = f"cast:editor-media-upload:{admin_user.pk}"
        cache.set(key, "other", timeout=60)
        try:
            response = admin_client.post(video_urls.edit, {"original": minimal_mp4})
        finally:
            cache.delete(key)

        assert response.status_code == 200
        assert response.context["form"].non_field_errors() == ["Another audio or video upload is already in progress."]
        assert "Another audio or video upload is already in progress." in response.content.decode()
        video_urls.video.refresh_from_db()
        assert video_urls.video.original.name == old_name

    def test_post_edit_video_maps_probe_failure(self, admin_client, video_urls, minimal_mp4, mocker):
        mocker.patch("cast.views.media.ingest_upload", side_effect=MediaProbeFailed)

        response = admin_client.post(video_urls.edit, {"title": "replacement", "original": minimal_mp4})

        assert response.status_code == 200
        assert response.context["form"].non_field_errors() == ["Video probing failed."]

    @pytest.mark.parametrize("old_poster", ["poster_ab12_xyz.jpg", "chosen.jpg", "poster_summer-0123456789ab.jpg"])
    def test_new_video_file_gets_a_new_still(
        self, admin_client, video_urls, minimal_mp4, mocker, django_capture_on_commit_callbacks, old_poster
    ):
        def create(video):
            video.poster.save("poster_new.jpg", ContentFile(b"new"), save=False)

        mocker.patch.object(Video, "_create_poster", create)
        video = video_urls.video
        video.poster.save(old_poster, ContentFile(b"old"))
        old_name = video.poster.name

        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.post(video_urls.edit, {"title": "new", "original": minimal_mp4})

        assert response.status_code == 302
        video.refresh_from_db()
        chosen = old_poster != "poster_ab12_xyz.jpg"
        assert (video.poster.name == old_name) == chosen
        assert video.poster.storage.exists(old_name) == chosen
        with video.poster.open() as file:
            assert file.read() == (b"old" if chosen else b"new")
        video.poster.delete(save=False)

    def test_post_edit_video_original(self, admin_client, video_urls, minimal_mp4, django_capture_on_commit_callbacks):
        old_name = video_urls.video.original.name
        storage = video_urls.video.original.storage
        post_data = {
            "title": "asdf",
            "original": minimal_mp4,
        }
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            r = admin_client.post(video_urls.edit, post_data)

        # make sure we get redirected to index
        assert r.status_code == 302
        assert r.url == video_urls.index

        video_urls.video.refresh_from_db()
        new_name = video_urls.video.original.name
        assert new_name != old_name
        assert storage.exists(old_name) and storage.exists(new_name)

        assert callbacks
        for callback in callbacks:
            callback()
        assert not storage.exists(old_name)
        assert storage.exists(new_name)
        video_urls.video.original.delete(save=False)

    def test_post_edit_video_save_failure_keeps_old_file_and_name(self, admin_client, video_urls, minimal_mp4, mocker):
        video = video_urls.video
        old_name = video.original.name
        storage = video.original.storage
        delete = mocker.spy(storage, "delete")
        original_commit = FileFieldReplacementGuard.commit

        def fail_after_commit(guard):
            original_commit(guard)
            raise RuntimeError("replacement commit failed")

        mocker.patch.object(FileFieldReplacementGuard, "commit", fail_after_commit)

        with pytest.raises(RuntimeError, match="replacement commit failed"):
            admin_client.post(video_urls.edit, {"title": "replacement", "original": minimal_mp4})

        video.refresh_from_db()
        assert video.original.name == old_name
        assert storage.exists(old_name)
        deleted_names = [call.args[0] for call in delete.call_args_list]
        assert deleted_names and old_name not in deleted_names
        assert all(not storage.exists(name) for name in deleted_names)

    def test_post_edit_video_original_without_existing_file(self, admin_client, video_without_original, minimal_mp4):
        edit_url = reverse("castvideo:edit", args=(video_without_original.id,))

        r = admin_client.post(edit_url, {"title": "asdf", "original": minimal_mp4})

        assert r.status_code == 302
        assert r.url == reverse("castvideo:index")


class TestVideoDelete:
    pytestmark = pytest.mark.django_db

    def test_get_delete_video(self, admin_client, video_urls):
        r = admin_client.get(video_urls.delete)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert "Are you sure you want to delete this video?" in content

    def test_post_delete_video(self, admin_client, video_urls):
        video = video_urls.video
        # deletion requires the signed confirmation of the reviewed generation
        token = admin_client.get(video_urls.delete).context["delete_confirmation"]
        r = admin_client.post(video_urls.delete, {"confirmation": token})

        # make sure we get redirected to index
        assert r.status_code == 302
        assert r.url == video_urls.index

        # make sure video was deleted
        with pytest.raises(Video.DoesNotExist):
            video.refresh_from_db()


class TestVideoChosen:
    pytestmark = pytest.mark.django_db

    def test_get_chosen_video_not_found(self, admin_client, video_urls):
        video = video_urls.video
        video.delete()
        r = admin_client.get(video_urls.chosen)

        assert r.status_code == 404

    def test_get_chosen_video_success(self, admin_client, video_urls):
        video = video_urls.video
        r = admin_client.get(video_urls.chosen)

        assert r.status_code == 200

        # make sure returned data belongs to the right video instance
        data = r.json()
        assert data["result"]["title"] == video.title


class TestVideoChooser:
    pytestmark = pytest.mark.django_db

    def test_get_video_in_chooser(self, admin_client, video_urls):
        video = video_urls.video
        r = admin_client.get(video_urls.chooser)

        assert r.status_code == 200

        # make sure existing video is in chooser
        content = r.content.decode("utf-8")
        assert video.title in content

        # make sure prefix for form fields is set
        assert "media-chooser-upload" in content

    def test_get_video_chooser_with_search(self, admin_client, video_urls):
        r = admin_client.get(video_urls.chooser, {"q": video_urls.video.title})

        assert r.status_code == 200

        # make sure searched video is included in results
        assert r.context["videos"][0] == video_urls.video

    def test_get_video_chooser_with_search_invalid(self, admin_client, video_urls):
        # {"p": "1"} (page 1) leads to the search form being invalid
        r = admin_client.get(video_urls.chooser, {"p": "1"})

        assert r.status_code == 200

        # make sure searched video is included in results
        assert r.context["videos"][0] == video_urls.video

    def test_get_video_chooser_with_empty_normalized_search(self, admin_client, video_urls):
        r = admin_client.get(video_urls.chooser, {"q": "---\x00"})

        assert r.status_code == 200
        assert r.context["query_string"] is None
        assert r.context["is_searching"] is False
        assert r.context["videos"][0] == video_urls.video

    def test_get_video_chooser_with_pagination(self, admin_client, user):
        video_models = []
        for i in range(1, 3):
            video = Video(user=user, title=f"video {i}")
            video.save()
            video_models.append(video)
        chooser_url = reverse("castvideo:chooser")
        with patch("cast.views.media.CHOOSER_PAGINATION", return_value=1):
            r = admin_client.get(chooser_url, {"p": "1"})
        videos = r.context["videos"]

        # make sure we got last video from first page
        assert len(videos) == 1
        assert videos[0] == video_models[-1]

        with patch("cast.views.media.CHOOSER_PAGINATION", return_value=1):
            r = admin_client.get(chooser_url, {"p": "2"})
        videos = r.context["videos"]

        # make sure we got first video from last page
        assert len(videos) == 1
        assert videos[0] == video_models[0]


class TestVideoChooserUpload:
    pytestmark = pytest.mark.django_db

    def test_get_video_in_chooser_upload(self, admin_client, video_urls):
        video = video_urls.video
        r = admin_client.get(video_urls.chooser_upload)

        assert r.status_code == 200
        content = r.content.decode("utf-8")
        assert video.title in content

    def test_get_video_chooser_upload_respects_chooser_pagination(self, admin_client, user):
        for i in range(2):
            Video.objects.create(user=user, title=f"video {i}")

        with patch("cast.views.media.CHOOSER_PAGINATION", 1):
            r = admin_client.get(reverse("castvideo:chooser_upload"))

        assert r.status_code == 200
        assert len(r.context["videos"]) == 1

    def test_get_video_chooser_upload_uses_default_chooser_pagination(self, admin_client, user):
        for i in range(11):
            Video.objects.create(user=user, title=f"video {i}")

        r = admin_client.get(reverse("castvideo:chooser_upload"))

        assert r.status_code == 200
        assert len(r.context["videos"]) == 10

    def test_post_upload_video_form_invalid(self, admin_client):
        upload_url = reverse("castvideo:chooser_upload")
        post_data = {"foo": "bar"}
        r = admin_client.post(upload_url, post_data)

        assert r.status_code == 200

        # make sure error is reported
        assert r.context["uploadform"].errors["original"][0] in r.json()["html"]

    def test_post_upload_video(self, admin_client, minimal_mp4):
        upload_url = reverse("castvideo:chooser_upload")
        prefix = "media-chooser-upload"
        post_data = {
            f"{prefix}-title": "foobar",
            f"{prefix}-tags": "foo,bar,baz",
            f"{prefix}-original": minimal_mp4,
        }
        r = admin_client.post(upload_url, post_data)

        assert r.status_code == 200

        # make sure field were saved correctly
        video = Video.objects.first()
        assert video.title == post_data[f"{prefix}-title"]

        actual_tags = {t.name for t in video.tags.all()}
        expected_tags = set(post_data[f"{prefix}-tags"].split(","))
        assert actual_tags == expected_tags
