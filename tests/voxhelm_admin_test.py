import re
import warnings
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils.crypto import salted_hmac

from cast.models import Audio, Contributor, EpisodeContributor, Transcript, TranscriptGeneration, VoxhelmSettings
from cast.models.voxhelm_settings import api_token_version, ordinary_settings_version
from cast.views import voxhelm as voxhelm_views
from cast.voxhelm import TranscriptSubmission, VoxhelmError, build_audio_task_ref
from cast.wagtail_hooks import GenerateEpisodeTranscriptMenuItem


def rendered_voxhelm_versions(response):
    return {
        name: re.search(rf'<input[^>]*name="{name}"[^>]*value="([^"]*)"', response.content.decode()).group(1)
        for name in ("settings_version", "api_token_version")
    }


@pytest.fixture
def limited_admin_client(client):
    user = get_user_model().objects.create_user(
        username="limited-admin",
        password="password",
        is_staff=True,
    )
    group = Group.objects.create(name="Limited Admins")
    group.permissions.add(Permission.objects.get(codename="access_admin", content_type__app_label="wagtailadmin"))
    group.user_set.add(user)
    assert client.login(username="limited-admin", password="password")
    return client


@pytest.mark.django_db
def test_voxhelm_settings_edit_masks_and_preserves_token(admin_client, site):
    VoxhelmSettings.objects.update_or_create(
        site=site,
        defaults={
            "api_token": "very-secret-token",
            "model": "auto",
            "language": "",
            "diarization_enabled": True,
        },
    )
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))

    response = admin_client.get(edit_url)

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "very-secret-token" not in content
    assert "A token is configured" in content
    assert "Leave blank to keep the existing token" in content

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            edit_url,
            {
                "api_token": "",
                "settings_version": ordinary_settings_version(VoxhelmSettings.for_site(site)),
                "model": "whisper-1",
                "language": "de",
                "diarization_enabled": "false",
            },
            follow=True,
        )

    assert response.status_code == 200
    setting = VoxhelmSettings.for_site(site)
    assert not hasattr(setting, "api_base")
    assert setting.api_token == "very-secret-token"
    assert setting.model == "whisper-1"
    assert setting.language == "de"
    assert setting.diarization_enabled is False

    versions = rendered_voxhelm_versions(response)
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            edit_url,
            {
                **versions,
                "api_token": "replacement-token",
                "model": "whisper-1",
                "language": "de",
                "diarization_enabled": "true",
            },
            follow=True,
        )

    assert response.status_code == 200
    setting.refresh_from_db()
    assert setting.api_token == "replacement-token"
    assert setting.diarization_enabled is True


@pytest.mark.django_db
def test_voxhelm_settings_new_instance_allows_empty_token(admin_client, site):
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            edit_url,
            {
                "api_token": "",
                "settings_version": admin_client.get(edit_url).context["form"]["settings_version"].value(),
                "model": "",
                "language": "",
                "diarization_enabled": "unknown",
            },
            follow=True,
        )

    assert response.status_code == 200
    setting = VoxhelmSettings.for_site(site)
    assert setting.api_token == ""
    assert setting.diarization_enabled is None


@pytest.mark.django_db
def test_episode_edit_page_shows_generate_transcript_action(admin_client, episode, settings):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    edit_url = reverse("wagtailadmin_pages:edit", args=(episode.pk,))
    response = admin_client.get(f"{edit_url}?show=comments&tab=content")

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    expected_action = f"{reverse('cast-voxhelm:generate_episode', args=(episode.pk,))}?{urlencode({'next': f'{edit_url}?show=comments&tab=content'})}"
    assert "Generate transcript" in content
    assert expected_action in content
    assert "button-secondary button-longrunning" not in content


@pytest.mark.django_db
def test_episode_edit_page_hides_generate_transcript_action_when_unconfigured(
    admin_client, episode, settings, monkeypatch
):
    settings.CAST_VOXHELM_API_BASE = ""
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)

    response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(episode.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert reverse("cast-voxhelm:generate_episode", args=(episode.pk,)) not in content
    assert "action-generate-transcript" not in content


@pytest.mark.django_db
def test_episode_edit_page_shows_generate_transcript_action_with_site_config(
    admin_client, episode, settings, monkeypatch
):
    # Deployment base URL plus a site-level token.
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)
    site = episode.get_site()
    assert site is not None
    VoxhelmSettings.objects.update_or_create(
        site=site,
        defaults={"api_token": "secret"},
    )

    response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(episode.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Generate transcript" in content
    assert reverse("cast-voxhelm:generate_episode", args=(episode.pk,)) in content


@pytest.mark.django_db
def test_episode_edit_page_shows_transcript_generation_status(admin_client, episode):
    audio = episode.podcast_audio
    assert audio is not None
    TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.RUNNING,
        task_ref=build_audio_task_ref(audio.pk),
        voxhelm_job_id="job-episode",
    )

    response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(episode.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Transcript status:" in content
    assert "Running" in content
    assert 'class="cast-transcript-status w-mb-4"' in content
    assert '<a role="status">' not in content
    assert 'class="help-block"' not in content


@pytest.mark.django_db
def test_episode_edit_page_links_succeeded_transcript(admin_client, episode):
    audio = episode.podcast_audio
    assert audio is not None
    transcript = Transcript.objects.create(audio=audio)
    TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.SUCCEEDED,
        task_ref=build_audio_task_ref(audio.pk),
        voxhelm_job_id="job-episode",
    )

    response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(episode.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Succeeded" in content
    assert "Edit transcript" in content
    assert reverse("cast-transcript:edit", args=(transcript.pk,)) in content
    assert '<a role="status">' not in content


@pytest.mark.django_db
def test_audio_edit_page_shows_generate_transcript_action(admin_client, audio, settings):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    response = admin_client.get(reverse("castaudio:edit", args=(audio.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Generate transcript" in content
    assert reverse("cast-voxhelm:generate_audio", args=(audio.pk,)) in content
    assert 'class="button button-secondary"' in content
    assert "button-longrunning" not in content


@pytest.mark.django_db
def test_audio_edit_page_hides_generate_transcript_action_when_unconfigured(
    admin_client, audio, settings, monkeypatch
):
    settings.CAST_VOXHELM_API_BASE = ""
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)

    response = admin_client.get(reverse("castaudio:edit", args=(audio.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Generate transcript" not in content
    assert f'action="{reverse("cast-voxhelm:generate_audio", args=(audio.pk,))}"' not in content


@pytest.mark.django_db
def test_audio_edit_page_shows_generate_transcript_action_with_site_config(
    admin_client, audio, site, settings, monkeypatch
):
    # Deployment base URL plus a site-level token.
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)
    VoxhelmSettings.objects.update_or_create(
        site=site,
        defaults={"api_token": "secret"},
    )

    response = admin_client.get(reverse("castaudio:edit", args=(audio.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Generate transcript" in content
    assert reverse("cast-voxhelm:generate_audio", args=(audio.pk,)) in content


@pytest.mark.django_db
def test_audio_edit_page_shows_transcript_generation_status(admin_client, audio):
    TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.FAILED,
        task_ref=build_audio_task_ref(audio.pk),
        error_message="upstream broke",
    )

    response = admin_client.get(reverse("castaudio:edit", args=(audio.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Transcript status:" in content
    assert "Failed" in content
    assert "upstream broke" in content
    assert 'class="cast-transcript-status"' in content
    assert 'class="help-block"' not in content


@pytest.mark.django_db
def test_audio_edit_page_shows_transcript_generation_status_when_unconfigured(
    admin_client, audio, settings, monkeypatch
):
    settings.CAST_VOXHELM_API_BASE = ""
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)
    TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.FAILED,
        task_ref=build_audio_task_ref(audio.pk),
        error_message="upstream broke",
    )

    response = admin_client.get(reverse("castaudio:edit", args=(audio.pk,)))

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Transcript status:" in content
    assert "Failed" in content
    assert "upstream broke" in content
    assert "Generate transcript" not in content
    assert f'action="{reverse("cast-voxhelm:generate_audio", args=(audio.pk,))}"' not in content


@pytest.mark.django_db
def test_generate_episode_transcript_from_wagtail_admin(admin_client, episode, mocker):
    audio = episode.podcast_audio
    assert audio is not None
    generation = TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.QUEUED,
        task_ref=build_audio_task_ref(audio.pk),
    )
    enqueue = mocker.patch(
        "cast.views.voxhelm.enqueue_audio_transcript_generation",
        return_value=type("Result", (), {"generation": generation, "enqueued": True})(),
    )

    edit_url = reverse("wagtailadmin_pages:edit", args=(episode.pk,))
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            f"{reverse('cast-voxhelm:generate_episode', args=(episode.pk,))}?next={edit_url}", follow=True
        )

    assert response.status_code == 200
    assert response.redirect_chain[0][0] == edit_url
    enqueue.assert_called_once()
    assert enqueue.call_args.kwargs["audio"] == audio
    assert enqueue.call_args.kwargs["request_or_site"] == episode.get_site()
    assert enqueue.call_args.kwargs["requested_by"] == mocker.ANY
    assert enqueue.call_args.kwargs["episode"].pk == episode.pk
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any("Transcript generation queued for" in message and episode.title in message for message in messages)


@pytest.mark.django_db
def test_generate_episode_transcript_uses_draft_contributor_assignments(admin_client, episode, mocker):
    audio = episode.podcast_audio
    assert audio is not None
    contributor = Contributor.objects.create(display_name="Draft Host", slug="draft-host")
    episode.contributor_assignments.add(
        EpisodeContributor(
            contributor=contributor,
            role=EpisodeContributor.ROLE_HOST,
        )
    )
    episode.save_revision()
    generation = TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.QUEUED,
        task_ref=build_audio_task_ref(audio.pk),
    )
    enqueue = mocker.patch(
        "cast.views.voxhelm.enqueue_audio_transcript_generation",
        return_value=type("Result", (), {"generation": generation, "enqueued": True})(),
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)), follow=True)

    assert response.status_code == 200
    draft_episode = enqueue.call_args.kwargs["episode"]
    assert draft_episode.pk == episode.pk
    assert EpisodeContributor.objects.filter(episode=episode).count() == 0
    assert [assignment.display_name for assignment in draft_episode.contributor_assignments.all()] == ["Draft Host"]


@pytest.mark.django_db
def test_generate_episode_transcript_authorizes_exact_draft_audio(admin_client, episode, mocker):
    live_audio = episode.podcast_audio
    assert live_audio is not None
    draft_audio = Audio.objects.create(user=episode.owner, title="Draft-only audio")
    episode.podcast_audio = draft_audio
    episode.save_revision()
    episode.refresh_from_db()
    assert episode.podcast_audio == live_audio

    def can_change_audio(*, request, audio):
        return audio == live_audio

    mocker.patch("cast.views.voxhelm.user_can_generate_transcript_for_audio", side_effect=can_change_audio)
    enqueue = mocker.patch("cast.views.voxhelm.enqueue_audio_transcript_generation")

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)))

    assert response.status_code == 302
    assert response.url == reverse("wagtailadmin_home")
    enqueue.assert_not_called()


@pytest.mark.django_db
def test_generate_audio_transcript_from_wagtail_admin(admin_client, episode, mocker):
    audio = episode.podcast_audio
    assert audio is not None
    generation = TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.QUEUED,
        task_ref=build_audio_task_ref(audio.pk),
    )
    enqueue = mocker.patch(
        "cast.views.voxhelm.enqueue_audio_transcript_generation",
        return_value=type("Result", (), {"generation": generation, "enqueued": True})(),
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    enqueue.assert_called_once_with(
        audio=audio, request_or_site=episode.get_site(), requested_by=mocker.ANY, regeneration_token=""
    )
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any("Transcript generation queued for" in message and audio.title in message for message in messages)
    content = response.content.decode("utf-8")
    assert "Save" in content
    assert "Transcript status:" in content
    assert "Queued" in content


@pytest.mark.django_db
def test_generate_audio_transcript_honors_disabled_audio_mode(admin_client, episode, settings, mocker):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    settings.CAST_VOXHELM_DIARIZATION_ENABLED = True
    audio = episode.podcast_audio
    assert audio is not None
    audio.transcript_diarization_mode = Audio.TranscriptDiarizationMode.DISABLED
    audio.save(update_fields=["transcript_diarization_mode"], duration=False, cache_file_sizes=False)
    task_ref = build_audio_task_ref(audio.pk)
    submit = mocker.patch(
        "cast.voxhelm.VoxhelmTranscriptService.submit_for_audio",
        return_value=TranscriptSubmission(
            job_id="job-disabled-admin",
            source_url="https://media.example.com/audio.m4a",
            task_ref=task_ref,
            job_payload={"id": "job-disabled-admin", "state": "queued"},
        ),
    )
    enqueue_mock = mocker.Mock(return_value=SimpleNamespace(id="task-disabled-admin"))
    mocker.patch("cast.voxhelm_tasks.complete_transcript_generation", new=SimpleNamespace(enqueue=enqueue_mock))

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    generation = TranscriptGeneration.objects.get(audio=audio)
    assert generation.task_ref == task_ref
    submit.assert_called_once_with(audio, task_ref=task_ref, episode=None)


@pytest.mark.django_db
def test_generate_episode_transcript_honors_enabled_audio_mode_and_draft_speaker_count(
    admin_client, episode, settings, mocker
):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    settings.CAST_VOXHELM_DIARIZATION_ENABLED = False
    audio = episode.podcast_audio
    assert audio is not None
    audio.transcript_diarization_mode = Audio.TranscriptDiarizationMode.ENABLED
    audio.save(update_fields=["transcript_diarization_mode"], duration=False, cache_file_sizes=False)
    first = Contributor.objects.create(display_name="Admin First", slug="admin-enabled-first")
    second = Contributor.objects.create(display_name="Admin Second", slug="admin-enabled-second")
    episode.contributor_assignments.add(EpisodeContributor(contributor=first, role=EpisodeContributor.ROLE_HOST))
    episode.contributor_assignments.add(EpisodeContributor(contributor=second, role=EpisodeContributor.ROLE_GUEST))
    episode.save_revision()
    task_ref = build_audio_task_ref(audio.pk, diarization_enabled=True, diarization_speaker_count=2)
    submit = mocker.patch(
        "cast.voxhelm.VoxhelmTranscriptService.submit_for_audio",
        return_value=TranscriptSubmission(
            job_id="job-enabled-admin",
            source_url="https://media.example.com/audio.m4a",
            task_ref=task_ref,
            job_payload={"id": "job-enabled-admin", "state": "queued"},
        ),
    )
    enqueue_mock = mocker.Mock(return_value=SimpleNamespace(id="task-enabled-admin"))
    mocker.patch("cast.voxhelm_tasks.complete_transcript_generation", new=SimpleNamespace(enqueue=enqueue_mock))

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)), follow=True)

    assert response.status_code == 200
    generation = TranscriptGeneration.objects.get(audio=audio)
    assert generation.task_ref == task_ref
    assert submit.call_args.kwargs["task_ref"] == task_ref
    assert submit.call_args.kwargs["episode"].pk == episode.pk


@pytest.mark.django_db
def test_generate_audio_transcript_reports_errors(admin_client, episode, mocker):
    audio = episode.podcast_audio
    assert audio is not None
    enqueue = mocker.patch("cast.views.voxhelm.enqueue_audio_transcript_generation")
    enqueue.side_effect = VoxhelmError("upstream broke")

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any("Transcript generation failed: upstream broke" in message for message in messages)


@pytest.mark.django_db
def test_generate_episode_transcript_reports_missing_site_token(admin_client, episode, settings, monkeypatch):
    audio = episode.podcast_audio
    assert audio is not None
    site = episode.get_site()
    assert site is not None
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = ""
    monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)
    VoxhelmSettings.objects.update_or_create(
        site=site,
        defaults={
            "api_token": "",
        },
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any(
        "Transcript generation failed: CAST_VOXHELM_API_KEY must be configured" in message for message in messages
    )
    assert any("Voxhelm settings" in message for message in messages)


@pytest.mark.django_db
def test_generate_audio_transcript_reports_missing_api_base(admin_client, audio, settings, monkeypatch):
    settings.CAST_VOXHELM_API_BASE = ""
    settings.CAST_VOXHELM_API_KEY = "secret"
    monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any(
        "Transcript generation failed: CAST_VOXHELM_API_BASE must be configured" in message for message in messages
    )


@pytest.mark.django_db
def test_generate_audio_transcript_reports_invalid_boolean_setting(admin_client, audio, settings):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    settings.CAST_VOXHELM_DIARIZATION_ENABLED = "sometimes"

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any(
        "Transcript generation failed: CAST_VOXHELM_DIARIZATION_ENABLED must be configured as a boolean value"
        in message
        for message in messages
    )


@pytest.mark.django_db
def test_generate_audio_transcript_reports_invalid_numeric_setting(admin_client, audio, settings):
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    settings.CAST_VOXHELM_POLL_TIMEOUT = "6h"

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any(
        "Transcript generation failed: CAST_VOXHELM_POLL_TIMEOUT must be a finite duration" in message
        for message in messages
    )


@pytest.mark.django_db
def test_generate_audio_transcript_falls_back_to_request_site(admin_client, audio, site, mocker):
    generation = TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.QUEUED,
        task_ref=build_audio_task_ref(audio.pk),
    )
    enqueue = mocker.patch(
        "cast.views.voxhelm.enqueue_audio_transcript_generation",
        return_value=type("Result", (), {"generation": generation, "enqueued": True})(),
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    enqueue.assert_called_once_with(audio=audio, request_or_site=site, requested_by=mocker.ANY, regeneration_token="")


@pytest.mark.django_db
def test_generate_audio_transcript_requires_login(client, audio):
    response = client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)))

    assert response.status_code == 302
    assert reverse("wagtailadmin_login") in response.url


@pytest.mark.django_db
def test_generate_audio_transcript_denies_user_without_permissions(limited_admin_client, audio):
    response = limited_admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)))

    assert response.status_code == 302
    assert response.url == reverse("wagtailadmin_home")


@pytest.mark.django_db
def test_generate_episode_transcript_denies_user_without_permissions(limited_admin_client, episode):
    response = limited_admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)))

    assert response.status_code == 302
    assert response.url == reverse("wagtailadmin_home")


@pytest.mark.django_db
def test_episode_without_audio_hides_generate_transcript_action(
    admin_client, unpublished_episode_without_audio, settings
):
    # Configure Voxhelm so the hidden action is attributable to the missing audio, not the config gate.
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example"
    settings.CAST_VOXHELM_API_KEY = "secret"
    response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(unpublished_episode_without_audio.pk,)))

    assert response.status_code == 200
    assert "Generate transcript" not in response.content.decode("utf-8")


def test_generate_episode_transcript_menu_item_context_handles_missing_audio(user, unpublished_episode_without_audio):
    request = RequestFactory().get("/")
    request.user = user
    item = GenerateEpisodeTranscriptMenuItem(order=70)

    context = item.get_context_data(
        {
            "request": request,
            "page": unpublished_episode_without_audio,
            "view": "edit",
            "locked_for_user": False,
        }
    )

    assert context["transcript_generation_active"] is False
    assert "transcript_generation_status" not in context
    assert "transcript_generation_message" not in context


@pytest.mark.django_db
def test_generate_episode_transcript_denies_when_audio_is_missing(
    admin_client, unpublished_episode_without_audio, mocker
):
    mocker.patch("cast.views.voxhelm.user_can_generate_transcript_for_episode", return_value=True)

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            reverse("cast-voxhelm:generate_episode", args=(unpublished_episode_without_audio.pk,))
        )

    assert response.status_code == 302
    assert response.url == reverse("wagtailadmin_home")


@pytest.mark.django_db
def test_generate_episode_transcript_reports_errors(admin_client, episode, mocker):
    audio = episode.podcast_audio
    assert audio is not None
    enqueue = mocker.patch("cast.views.voxhelm.enqueue_audio_transcript_generation")
    enqueue.side_effect = VoxhelmError("episode broke")

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_episode", args=(episode.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any("Transcript generation failed: episode broke" in message for message in messages)


@pytest.mark.django_db
def test_generate_audio_transcript_duplicate_submission_reports_in_progress(admin_client, audio):
    TranscriptGeneration.objects.create(
        audio=audio,
        status=TranscriptGeneration.Status.RUNNING,
        task_ref=build_audio_task_ref(audio.pk),
        voxhelm_job_id="job-running",
        task_result_id="task-running",
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=(audio.pk,)), follow=True)

    assert response.status_code == 200
    messages = [message.message for message in get_messages(response.wsgi_request)]
    assert any("already in progress" in message for message in messages)


def test_get_redirect_url_prefers_safe_next():
    request = RequestFactory().post("/", {"next": "/cms/pages/1/edit/"})

    assert voxhelm_views._get_redirect_url(request, "/fallback/") == "/cms/pages/1/edit/"


def test_get_redirect_url_rejects_protocol_relative_next():
    request = RequestFactory().post("/", {"next": "//evil.example/cms/pages/1/edit/"})

    assert voxhelm_views._get_redirect_url(request, "/fallback/") == "/fallback/"


@pytest.mark.django_db
def test_user_can_generate_transcript_for_episode_returns_false_without_page_permissions(user, episode):
    request = RequestFactory().get("/")
    request.user = user

    assert voxhelm_views.user_can_generate_transcript_for_episode(request=request, episode=episode) is False


@pytest.mark.django_db
def test_voxhelm_settings_form_has_no_api_base_field(admin_client, site):
    setting, _ = VoxhelmSettings.objects.update_or_create(site=site, defaults={"api_token": "stored-key"})
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))
    content = admin_client.get(edit_url).content.decode()
    assert 'name="api_base"' not in content
    assert "CAST_VOXHELM_API_BASE" in content
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            edit_url,
            {
                "api_base": "http://127.0.0.1:9999/admin#",
                "api_token": "",
                "settings_version": ordinary_settings_version(setting),
                "model": "",
                "language": "",
            },
            follow=True,
        )
    assert response.status_code == 200
    setting.refresh_from_db()
    assert setting.api_token == "stored-key"
    assert not hasattr(setting, "api_base")


@pytest.mark.django_db
@pytest.mark.parametrize("stored_token", ["stored-key", ""])
def test_voxhelm_site_token_can_be_cleared(admin_client, site, stored_token):
    setting, _ = VoxhelmSettings.objects.update_or_create(site=site, defaults={"api_token": stored_token})
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))
    versions = rendered_voxhelm_versions(admin_client.get(edit_url))
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            edit_url,
            {
                **versions,
                "api_token": "",
                "clear_api_token": "on",
                "model": "",
                "language": "",
            },
        )
    assert response.status_code == 302
    setting.refresh_from_db()
    assert setting.api_token == ""


@pytest.mark.django_db
def test_voxhelm_stale_token_removal_stays_stale_on_resubmit(admin_client, site):
    setting = VoxhelmSettings.objects.create(site=site, api_token="original-synthetic")
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))
    stale_versions = rendered_voxhelm_versions(admin_client.get(edit_url))
    fresh_versions = rendered_voxhelm_versions(admin_client.get(edit_url))
    with TestCase.captureOnCommitCallbacks(execute=True):
        rotation = admin_client.post(edit_url, {**fresh_versions, "api_token": "rotated-synthetic"})
    assert rotation.status_code == 302

    removal = {"clear_api_token": "on"}
    response = admin_client.post(edit_url, {**stale_versions, **removal})
    assert response.status_code == 200
    assert "Reload settings before replacing or removing it" in response.content.decode()
    assert response.context["form"]["clear_api_token"].value() is True
    setting.refresh_from_db()
    assert setting.api_token == "rotated-synthetic"

    retry_versions = rendered_voxhelm_versions(response)
    response = admin_client.post(edit_url, {**retry_versions, **removal})
    assert response.status_code == 200
    assert "Reload settings before replacing or removing it" in response.content.decode()
    setting.refresh_from_db()
    assert setting.api_token == "rotated-synthetic"
    assert retry_versions == stale_versions
    assert (
        rendered_voxhelm_versions(admin_client.get(edit_url))["api_token_version"]
        != stale_versions["api_token_version"]
    )


def test_voxhelm_token_version_is_an_explicit_sha256_fingerprint():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        version = api_token_version("synthetic-token")
    assert version == salted_hmac("cast.voxhelm.api_token_version", "synthetic-token", algorithm="sha256").hexdigest()
    assert len(version) == 64


@pytest.mark.django_db
def test_voxhelm_token_replacement_round_trips_the_rendered_version(admin_client, site):
    setting = VoxhelmSettings.objects.create(site=site, api_token="original-synthetic")
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))
    versions = rendered_voxhelm_versions(admin_client.get(edit_url))
    assert versions["api_token_version"] == api_token_version("original-synthetic")

    with warnings.catch_warnings():
        warnings.simplefilter("error", PendingDeprecationWarning)
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = admin_client.post(edit_url, {**versions, "api_token": "rotated-synthetic"})

    assert response.status_code == 302
    setting.refresh_from_db()
    assert setting.api_token == "rotated-synthetic"


@pytest.mark.django_db
def test_voxhelm_token_replacement_rejects_a_legacy_sha1_version(admin_client, site):
    """A form rendered before the switch to SHA-256 carries an outdated fingerprint and must reload."""
    setting = VoxhelmSettings.objects.create(site=site, api_token="original-synthetic")
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))
    versions = rendered_voxhelm_versions(admin_client.get(edit_url))
    legacy_version = salted_hmac("cast.voxhelm.api_token_version", "original-synthetic", algorithm="sha1").hexdigest()

    response = admin_client.post(edit_url, {**versions, "api_token_version": legacy_version, "api_token": "rotated"})

    assert response.status_code == 200
    assert "Reload settings before replacing or removing it" in response.content.decode()
    setting.refresh_from_db()
    assert setting.api_token == "original-synthetic"


@pytest.mark.django_db
def test_voxhelm_site_token_clear_conflicts_with_new_token(admin_client, site):
    setting, _ = VoxhelmSettings.objects.update_or_create(site=site, defaults={"api_token": "stored-key"})
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = admin_client.post(
            reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk)),
            {
                "api_token": "new-key",
                "settings_version": ordinary_settings_version(setting),
                "clear_api_token": "on",
                "model": "",
                "language": "",
            },
        )
    assert response.status_code == 200
    assert "Either enter a new token or remove the stored one, not both." in response.content.decode()
    setting.refresh_from_db()
    assert setting.api_token == "stored-key"


@pytest.mark.django_db
def test_voxhelm_settings_boolean_choices_and_effective_values(admin_client, site, settings, monkeypatch):
    for name in ("CAST_VOXHELM_DIARIZATION_ENABLED", "CAST_VOXHELM_KNOWN_SPEAKER_ENABLED"):
        if hasattr(settings, name):
            delattr(settings, name)
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CAST_VOXHELM_DIARIZATION_ENABLED", "true")
    VoxhelmSettings.objects.update_or_create(
        site=site, defaults={"diarization_enabled": None, "known_speaker_enabled": None}
    )
    edit_url = reverse("wagtailsettings:edit", args=("cast", "voxhelmsettings", site.pk))

    content = admin_client.get(edit_url).content.decode("utf-8")

    assert "Not set here: use the Django setting or environment variable" in content
    assert "Enabled for this site (overrides Django settings and environment)" in content
    assert "Disabled for this site (overrides Django settings and environment)" in content
    assert "Currently enabled by the environment variable CAST_VOXHELM_DIARIZATION_ENABLED." in content
    assert "Currently disabled by the built-in default CAST_VOXHELM_KNOWN_SPEAKER_ENABLED." in content

    VoxhelmSettings.objects.filter(site=site).update(diarization_enabled=False)
    settings.CAST_VOXHELM_KNOWN_SPEAKER_ENABLED = True
    content = admin_client.get(edit_url).content.decode("utf-8")
    assert "Currently disabled by this site setting." in content
    assert "Currently enabled by the Django setting CAST_VOXHELM_KNOWN_SPEAKER_ENABLED." in content

    settings.CAST_VOXHELM_KNOWN_SPEAKER_ENABLED = "sometimes"
    content = admin_client.get(edit_url).content.decode("utf-8")
    assert "Currently invalid: CAST_VOXHELM_KNOWN_SPEAKER_ENABLED must be configured as a boolean value" in content


@pytest.mark.django_db
def test_voxhelm_settings_form_subclass_without_boolean_fields():
    from cast.models.voxhelm_settings import VoxhelmSettingsForm

    form_class = type(
        "TokenOnlyVoxhelmSettingsForm",
        (VoxhelmSettingsForm,),
        {"Meta": type("Meta", (), {"model": VoxhelmSettings, "fields": ["api_token"]})},
    )
    form = form_class(instance=VoxhelmSettings())

    assert set(form.fields) == {"api_token", "clear_api_token", "settings_version"}
