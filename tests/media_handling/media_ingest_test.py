import re
import subprocess
from types import SimpleNamespace

import pytest
from django.core.cache import cache

from cast import media_ingest
from cast.models.audio import AudioDurationProbeError, AudioDurationProbeTimeout
from tests.factories import UserFactory


class TestUploadLock:
    pytestmark = pytest.mark.django_db

    def test_uses_owner_token_and_requested_ttl(self, mocker):
        user = UserFactory()
        cache_mock = mocker.patch("cast.media_ingest.cache")
        cache_mock.add.return_value = True

        with media_ingest.upload_lock(user, seconds=45):
            owner = cache_mock.add.call_args.args[1]
            cache_mock.get.return_value = owner
            assert len(owner) == 32

        cache_mock.add.assert_called_once_with(f"cast:editor-media-upload:{user.pk}", owner, timeout=45)
        cache_mock.delete.assert_not_called()

    def test_does_not_release_a_successor_lock(self):
        user = UserFactory()
        key = f"cast:editor-media-upload:{user.pk}"
        cache.delete(key)

        with media_ingest.upload_lock(user):
            cache.set(key, "successor", timeout=60)

        assert cache.get(key) == "successor"
        cache.delete(key)

    def test_nested_lock_is_refused(self):
        user = UserFactory()
        key = f"cast:editor-media-upload:{user.pk}"
        cache.delete(key)

        with media_ingest.upload_lock(user):
            with pytest.raises(media_ingest.MediaUploadInProgress):
                with media_ingest.upload_lock(user):
                    pass

        assert cache.get(key) is not None


def test_file_lock_excludes_only_active_uploads_by_same_user(settings, tmp_path):
    settings.CAST_MEDIA_UPLOAD_LOCK_DIR = str(tmp_path / "locks")
    user = SimpleNamespace(pk="custom/user")
    with pytest.raises(ConnectionAbortedError):
        with media_ingest.upload_lock(user):
            with pytest.raises(media_ingest.MediaUploadInProgress):
                with media_ingest.upload_lock(user):
                    pytest.fail("overlapping upload admitted")
            with media_ingest.upload_lock(SimpleNamespace(pk=2)):
                pass
            raise ConnectionAbortedError
    with media_ingest.upload_lock(user):
        pass
    with media_ingest.upload_lock(user):
        pass


def test_policies_read_current_settings(settings):
    settings.CAST_EDITOR_MEDIA_PROBE_SECONDS = 3.5
    settings.CAST_MEDIA_PROBE_SECONDS = 12.5

    assert media_ingest.editor_policy(("m4a",)) == media_ingest.IngestPolicy(3.5, ("m4a",))
    assert media_ingest.admin_policy(("original", "poster")) == media_ingest.IngestPolicy(12.5, ("original", "poster"))
    assert media_ingest.TRANSCRIPT_POLICY == media_ingest.IngestPolicy(None, ("podlove", "dote", "vtt"))


class FakeField:
    def __init__(self, name: str = "clip.mp3", *, committed: bool = False) -> None:
        self.name = name
        self._committed = committed
        self.file = None

    def save(self, name: str, content: object, *, save: bool) -> None:
        self._committed = True

    def __bool__(self) -> bool:
        return bool(self.name)

    def delete(self, *, save: bool) -> None:
        self.name = ""


class FakeForm:
    def __init__(self, error: Exception | None = None) -> None:
        self.instance = SimpleNamespace(
            pk=None,
            _meta=SimpleNamespace(label="cast.Fake"),
            upload=FakeField(),
            empty=FakeField(""),
            committed=FakeField("stored.mp3", committed=True),
        )
        self.error = error

    def save(self):
        if self.error is not None:
            raise self.error
        return self.instance


@pytest.mark.django_db
def test_ingest_upload_renames_files_and_applies_budget(mocker):
    form = FakeForm()
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    budget = mocker.patch("cast.media_ingest.media_probe_budget", wraps=media_ingest.media_probe_budget)

    result = media_ingest.ingest_upload(
        form,
        policy=media_ingest.IngestPolicy(4.5, ("upload", "empty", "committed")),
    )

    assert result is form.instance
    assert form.instance.upload.name.startswith("clip-")
    assert form.instance.upload.name.endswith(".mp3")
    assert form.instance.empty.name == ""
    assert form.instance.committed.name == "stored.mp3"
    budget.assert_called_once_with(4.5)


@pytest.mark.django_db
def test_ingest_upload_without_probe_budget(mocker):
    form = FakeForm()
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    budget = mocker.patch("cast.media_ingest.media_probe_budget")

    assert media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(None, ("upload",))) is form.instance
    budget.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (subprocess.TimeoutExpired("ffprobe", 1), media_ingest.MediaProbeTimeout),
        (AudioDurationProbeTimeout("timeout"), media_ingest.MediaProbeTimeout),
        (AudioDurationProbeError("failed"), media_ingest.MediaProbeFailed),
    ],
)
def test_ingest_upload_translates_probe_errors(error, expected, mocker):
    form = FakeForm(error)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    cleanup = mocker.patch("cast.media_ingest.cleanup_new_media_object", return_value=True)

    with pytest.raises(expected) as raised:
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(3, ("upload",)))

    assert raised.value.__cause__ is error
    cleanup.assert_called_once_with(form.instance, ("upload",))


@pytest.mark.django_db
def test_ingest_upload_preserves_unknown_errors_and_reports_cleanup_failure(mocker):
    error = RuntimeError("save failed")
    form = FakeForm(error)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    cleanup = mocker.patch("cast.media_ingest.cleanup_new_media_object", side_effect=[True, False])
    policy = media_ingest.IngestPolicy(None, ("upload",))

    with pytest.raises(RuntimeError, match="save failed"):
        media_ingest.ingest_upload(form, policy=policy)
    with pytest.raises(media_ingest.MediaIngestCleanupFailed) as raised:
        media_ingest.ingest_upload(form, policy=policy)

    assert raised.value.__cause__ is error
    assert re.fullmatch(r"clip-[0-9a-f]{12}\.mp3", form.instance.upload.name)
    assert cleanup.call_count == 2


@pytest.mark.django_db
@pytest.mark.parametrize("probe_seconds", [None, 3])
def test_ingest_upload_removes_only_new_files_when_tracking_fails(mocker, probe_seconds):
    form = FakeForm()
    form.instance.pk = 1
    error = RuntimeError("snapshot failed")
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    mocker.patch("cast.media_ingest.FileFieldReplacementGuard.track", side_effect=error)
    cleanup = mocker.patch("cast.media_ingest.cleanup_new_media_object")

    with pytest.raises(RuntimeError, match="snapshot failed"):
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(probe_seconds, ("upload", "committed")))

    cleanup.assert_not_called()
    assert form.instance.committed.name == "stored.mp3"
    assert bool(form.instance.upload) is (probe_seconds is None), "a file sent ahead is removed again"


def test_release_never_deletes_a_lock_acquired_after_comparison(mocker):
    user = SimpleNamespace(pk=91)
    key = media_ingest.upload_lock_key(user)
    cache.delete(key)
    real_get = cache.get

    def compare_then_replace(requested_key):
        owner = real_get(requested_key)
        cache.delete(requested_key)  # old lease expires
        assert cache.add(requested_key, "successor", timeout=60)
        return owner

    mocker.patch("cast.media_ingest.cache.get", side_effect=compare_then_replace)
    with media_ingest.upload_lock(user):
        pass
    with pytest.raises(media_ingest.MediaUploadInProgress):
        with media_ingest.upload_lock(user):
            pytest.fail("successor lease was deleted")
    cache.delete(key)


def test_cleanup_attempts_later_files_and_retains_failed_reference(mocker):
    failed = FakeField("retained.mp3")
    later = FakeField("removable.opus")
    mocker.patch.object(failed, "delete", side_effect=OSError("storage unavailable"))
    obj = SimpleNamespace(pk=4, _meta=SimpleNamespace(label="cast.Fake"), mp3=failed, opus=later, delete=mocker.Mock())
    assert not media_ingest.cleanup_new_media_object(obj, ("mp3", "opus"))
    assert later.name == ""
    assert failed.name == "retained.mp3"
    obj.delete.assert_not_called()

    # Retrying after storage recovers must also report a row-deletion failure.
    failed.delete.side_effect = None
    obj.delete.side_effect = OSError("row cleanup failed")
    assert not media_ingest.cleanup_new_media_object(obj, ("mp3", "opus"))
    obj.delete.assert_called_once_with()


@pytest.mark.django_db
def test_ingest_exhaustive_cleanup_keeps_primary_failure(mocker):
    primary = RuntimeError("ingest failed")
    form = FakeForm(primary)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({"using": "default"}, "default"))
    mocker.patch.object(form.instance.upload, "delete", side_effect=OSError("cannot delete first"))
    with pytest.raises(media_ingest.MediaIngestCleanupFailed) as raised:
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(None, ("upload", "committed")))
    assert raised.value.__cause__ is primary
    assert form.instance.committed.name == ""
    assert form.instance.upload.name


@pytest.mark.django_db
@pytest.mark.parametrize("primary", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("cleanup_error", [OSError, KeyboardInterrupt, SystemExit])
def test_interruption_keeps_primary_and_logs_recovery_key(mocker, caplog, primary, cleanup_error):
    error = primary("original interruption")
    form = FakeForm(error)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({}, "default"))
    mocker.patch.object(form.instance.upload, "delete", side_effect=cleanup_error("cannot remove"))
    with pytest.raises(primary) as raised:
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(None, ("upload", "committed")))
    assert raised.value is error
    assert form.instance.committed.name == ""
    assert f"recovery storage key={form.instance.upload.name}" in caplog.text
    assert "inspect logged recovery" in error.__notes__[0]


@pytest.mark.django_db
def test_interruption_survives_unexpected_rollback_failure(mocker):
    error = SystemExit("original interruption")
    form = FakeForm(error)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({}, "default"))
    mocker.patch("cast.media_ingest.cleanup_new_media_object", side_effect=KeyboardInterrupt)
    with pytest.raises(SystemExit) as raised:
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(None, ("upload",)))
    assert raised.value is error


@pytest.mark.django_db
@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_cleanup_interruption_after_ordinary_failure_is_not_swallowed(mocker, caplog, interruption):
    primary = ValueError("ordinary failure")
    form = FakeForm(primary)
    mocker.patch("cast.media_ingest.normalize_model_save_arguments", return_value=({}, "default"))
    mocker.patch.object(form.instance.upload, "delete", side_effect=interruption("stop"))
    committed_delete = mocker.spy(form.instance.committed, "delete")
    with pytest.raises(interruption) as raised:
        media_ingest.ingest_upload(form, policy=media_ingest.IngestPolicy(None, ("upload", "committed")))
    assert raised.value.__cause__ is primary
    # The remaining file was still attempted before the interruption propagated.
    assert committed_delete.called
    assert f"recovery storage key={form.instance.upload.name}" in caplog.text


@pytest.mark.django_db
def test_cleanup_helper_reraises_interruption_from_row_delete(mocker):
    form = FakeForm(ValueError("unused"))
    obj = form.instance
    mocker.patch.object(obj, "pk", 1, create=True)
    mocker.patch.object(obj, "delete", side_effect=KeyboardInterrupt, create=True)
    mocker.patch("cast.media_ingest._delete_field_file")
    with pytest.raises(KeyboardInterrupt):
        media_ingest.cleanup_new_media_object(obj, ("upload",))


@pytest.mark.django_db
@pytest.mark.parametrize("replace", [False, True])
def test_audio_is_transferred_without_an_open_transaction(
    admin_user, m4a_audio, monkeypatch, replace, django_capture_on_commit_callbacks
):
    from django.core.files.storage import storages
    from django.db import connection

    from cast.forms import AudioForm
    from cast.models import Audio

    storage = storages["default"]
    save = type(storage).save
    in_transaction = []
    outside = len(connection.savepoint_ids)

    def record(self, *args, **kwargs):
        # The test itself runs in a transaction, so a nested one is a savepoint.
        in_transaction.append(len(connection.savepoint_ids) > outside)
        return save(self, *args, **kwargs)

    monkeypatch.setattr(type(storage), "save", record)
    audio = Audio(user=admin_user)
    names = []
    for _ in range(1 + replace):
        m4a_audio.seek(0)
        form = AudioForm({"title": "audio"}, {"m4a": m4a_audio}, instance=audio, user=admin_user)
        assert form.is_valid(), form.errors
        policy = media_ingest.admin_policy(media_ingest.AUDIO_FILE_FIELDS)
        with django_capture_on_commit_callbacks(execute=True):
            audio = media_ingest.ingest_upload(form, policy=policy)
        names.append(audio.m4a.name)

    assert in_transaction == [False] * (1 + replace)
    stored = Audio.objects.get(pk=audio.pk)
    assert stored.m4a.name == names[-1]
    assert [storage.exists(name) for name in names] == [False] * replace + [True]
