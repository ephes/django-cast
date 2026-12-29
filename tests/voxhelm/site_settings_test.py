"""``CAST_VOXHELM_SITE_SETTINGS = False``: only the deployment configures Voxhelm."""

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse

from cast.models import TranscriptGeneration, VoxhelmSettings, voxhelm_settings
from cast.voxhelm import VoxhelmClient, voxhelm_configured
from cast.voxhelm_tasks import complete_transcript_generation
from cast.wagtail_hooks import register_voxhelm_settings_edit_url

pytestmark = pytest.mark.django_db


@pytest.fixture
def deployment(settings, site):
    settings.CAST_VOXHELM_SITE_SETTINGS = False
    settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example.com"
    settings.CAST_VOXHELM_API_KEY = "deployment-key"
    settings.CAST_VOXHELM_MODEL = "cohere"
    VoxhelmSettings.objects.update_or_create(
        site=site, defaults={"api_token": "stored-key", "model": "stored-model", "diarization_enabled": True}
    )
    return settings


def test_stored_settings_count_only_with_the_setting(deployment, site):
    client = VoxhelmClient.from_settings(request_or_site=site)
    assert (client.api_key, client.model, client.diarization_enabled) == ("deployment-key", "cohere", False)
    deployment.CAST_VOXHELM_API_BASE = deployment.CAST_VOXHELM_API_KEY = ""
    assert not voxhelm_configured(request_or_site=site)

    deployment.CAST_VOXHELM_SITE_SETTINGS = True
    deployment.CAST_VOXHELM_API_BASE = "https://voxhelm.example.com"
    client = VoxhelmClient.from_settings(request_or_site=site)
    assert (client.api_key, client.model, client.diarization_enabled) == ("stored-key", "stored-model", True)


@pytest.mark.parametrize("offered", [True, False])
def test_the_admin_offers_the_settings_only_with_the_setting(settings, mocker, offered):
    settings.CAST_VOXHELM_SITE_SETTINGS = offered
    register_setting = mocker.patch.object(voxhelm_settings, "register_setting")
    voxhelm_settings.register_voxhelm_settings()
    assert register_setting.called is offered
    assert bool(register_voxhelm_settings_edit_url()) is offered


NOT_NOW = "Transcripts cannot be generated at the moment."


def test_a_missing_configuration_is_only_named_in_the_log(deployment, admin_client, audio, caplog):
    deployment.CAST_VOXHELM_API_KEY = ""
    response = admin_client.post(reverse("cast-voxhelm:generate_audio", args=[audio.pk]))
    [message] = get_messages(response.wsgi_request)
    assert str(message).strip() == NOT_NOW
    assert "CAST_VOXHELM_API_KEY" in caplog.text


def test_a_wrong_configuration_is_only_named_in_the_log(deployment, api_client, admin_client, admin_user, episode):
    deployment.CAST_VOXHELM_DIARIZATION_ENABLED = "perhaps"
    pages = [
        admin_client.get(reverse("wagtailadmin_pages:edit", args=[episode.pk])),
        admin_client.get(reverse("castaudio:edit", args=[episode.podcast_audio_id])),
    ]
    api_client.force_authenticate(user=admin_user)
    address = reverse("cast:api:editor_episode_transcript", args=[episode.pk])
    pages += [api_client.get(address), api_client.post(address)]
    for page in pages:
        assert NOT_NOW in page.text and "CAST_VOXHELM" not in page.text


def test_a_worker_without_configuration_names_it_only_in_the_log(deployment, audio, caplog):
    deployment.CAST_VOXHELM_API_KEY = ""
    generation = TranscriptGeneration.objects.create(audio=audio, status=TranscriptGeneration.Status.QUEUED)
    with pytest.raises(ImproperlyConfigured):
        complete_transcript_generation.call(generation.pk, attempt_id=str(generation.attempt_id))
    generation.refresh_from_db()
    assert generation.error_message == NOT_NOW
    assert "CAST_VOXHELM_API_KEY" in caplog.text
