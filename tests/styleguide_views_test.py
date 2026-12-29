from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Group
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import Http404
from django.urls import reverse

from cast.models import Blog, Podcast, Post, TemplateBaseDirectory
from cast.styleguide import preview, seed, themes
from cast.views import styleguide as styleguide_view
from cast.views.styleguide import STYLEGUIDE_BLOG_SLUG, STYLEGUIDE_PODCAST_SLUG


def _call_styleguide_with_stubbed_content(monkeypatch, rf, path: str, *, session_theme: str | None = None):
    captured = {}

    monkeypatch.setattr(preview, "build_styleguide_data", lambda _request: object())
    monkeypatch.setattr(preview, "styleguide_context", lambda *_args, **_kwargs: {})

    def fake_render(_request, _template, context):
        captured["context"] = context
        return styleguide_view.HttpResponse("ok")

    monkeypatch.setattr(styleguide_view, "render", fake_render)

    request = rf.get(path)
    request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
    middleware = SessionMiddleware(lambda req: None)
    middleware.process_request(request)
    if session_theme is not None:
        request.session["template_base_dir"] = session_theme
    request.session.save()

    response = styleguide_view.styleguide(request)
    return response, request, captured["context"]


@pytest.mark.django_db
def test_styleguide_disabled_returns_404(settings, client):
    settings.CAST_ENABLE_STYLEGUIDE = False
    response = client.get(reverse("cast:styleguide"))
    assert response.status_code == 404


@pytest.mark.django_db
def test_styleguide_requires_login_and_staff(settings, client, user, mocker):
    settings.CAST_ENABLE_STYLEGUIDE = True
    seed = mocker.patch.object(preview, "build_styleguide_data")

    response = client.get(reverse("cast:styleguide") + "?theme=plain")
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("wagtailadmin_login"))
    assert "next=/cast/styleguide/%3Ftheme%3Dplain" in response["Location"]

    client.force_login(user)
    assert client.get(reverse("cast:styleguide")).status_code == 403
    user.is_staff = True
    user.is_active = False
    assert styleguide_view_status(user) == 403
    seed.assert_not_called()


def styleguide_view_status(user):
    from django.test import RequestFactory

    request = RequestFactory().get(reverse("cast:styleguide"))
    request.user = user
    try:
        styleguide_view.styleguide(request)
    except styleguide_view.PermissionDenied:
        return 403
    return 200  # pragma: no cover - the gate must not let inactive users through


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_enabled_renders_and_is_idempotent(settings, admin_client, site):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})

    response = admin_client.get(reverse("cast:styleguide"))
    assert response.status_code == 200
    assert response.context["styleguide_active_theme"] == "plain"
    styleguide_audio = response.context["styleguide_audio"]
    assert styleguide_audio is not None
    assert styleguide_audio.transcript.podlove is not None

    expected_posts = max(12, getattr(settings, "POST_LIST_PAGINATION", 5) + 1)
    assert Blog.objects.filter(slug="styleguide-blog").count() == 1
    assert Post.objects.filter(slug__startswith="styleguide-post").count() == expected_posts

    response_second = admin_client.get(reverse("cast:styleguide"))
    assert response_second.status_code == 200
    assert Blog.objects.filter(slug="styleguide-blog").count() == 1
    assert Post.objects.filter(slug__startswith="styleguide-post").count() == expected_posts


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_vue_theme_builds_payload(settings, rf, site, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    settings.CAST_CUSTOM_THEMES = [("vue", "Vue")]
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})

    captured = {}

    def fake_render(_request, _template, context):
        captured["context"] = context
        return styleguide_view.HttpResponse("ok")

    monkeypatch.setattr(styleguide_view, "render", fake_render)

    request = rf.get(f"{reverse('cast:styleguide')}?theme=vue")
    request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
    response = styleguide_view.styleguide(request)
    assert response.status_code == 200
    assert captured["context"]["styleguide_active_theme"] == "vue"
    payload = captured["context"]["styleguide_vue_payload"]
    assert payload["active_theme"] == "vue"
    assert payload["media_post_slug"]


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_seeds_comments_for_media_post(settings, admin_client, site, comments_enabled):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})

    response = admin_client.get(reverse("cast:styleguide"))
    assert response.status_code == 200

    from django.contrib.auth import get_user_model
    from django_comments import get_model as get_comment_model

    media_post = response.context["styleguide_media_post"]
    comment_model = get_comment_model()
    assert comment_model.objects.for_model(media_post).count() >= 2

    styleguide_user = get_user_model().objects.get(username=seed.STYLEGUIDE_USER_NAME)
    assert not styleguide_user.has_usable_password()
    assert not styleguide_user.is_active
    assert not styleguide_user.groups.filter(name="Moderators").exists()
    comments = (
        comment_model.objects.for_model(media_post).filter(user=styleguide_user).order_by("submit_date", "pk").all()
    )
    assert len(comments) >= 2
    comments[0].comment = "Old comment"
    comments[0].save(update_fields=["comment"])
    comments[1].comment = "Old reply"
    comments[1].save(update_fields=["comment"])

    response_second = admin_client.get(reverse("cast:styleguide"))
    assert response_second.status_code == 200

    refreshed = (
        comment_model.objects.for_model(media_post).filter(user=styleguide_user).order_by("submit_date", "pk").all()
    )
    assert "intentionally longer" in refreshed[0].comment
    assert "Threaded reply to show hierarchy" in refreshed[1].comment


@pytest.mark.django_db
def test_harden_styleguide_user_disables_login_and_removes_moderators():
    user = seed.User.objects.create_user("styleguide-hardening", password="styleguide-hardening")
    moderators, _ = Group.objects.get_or_create(name="Moderators")
    user.groups.add(moderators)

    hardened_user = seed._harden_styleguide_user(user)

    assert hardened_user.pk == user.pk
    assert not hardened_user.has_usable_password()
    assert not hardened_user.is_active
    assert not hardened_user.groups.filter(name="Moderators").exists()


@pytest.mark.django_db
def test_harden_styleguide_user_without_moderators_group():
    Group.objects.filter(name="Moderators").delete()
    user = seed.User.objects.create_user("styleguide-no-group", password="styleguide-no-group")

    hardened_user = seed._harden_styleguide_user(user)

    assert hardened_user.pk == user.pk
    assert not hardened_user.has_usable_password()
    assert not hardened_user.is_active


@pytest.mark.django_db
def test_harden_styleguide_user_is_idempotent():
    moderators, _ = Group.objects.get_or_create(name="Moderators")
    user = seed.User.objects.create_user("styleguide-idempotent", password="styleguide-idempotent")
    user.groups.add(moderators)

    first = seed._harden_styleguide_user(user)
    second = seed._harden_styleguide_user(user)

    assert first.pk == second.pk == user.pk
    assert not second.has_usable_password()
    assert not second.is_active
    assert not second.groups.filter(name="Moderators").exists()


@pytest.mark.django_db
def test_styleguide_theme_switch_does_not_persist_session(settings, rf, site, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})

    response, request, context = _call_styleguide_with_stubbed_content(
        monkeypatch,
        rf,
        f"{reverse('cast:styleguide')}?theme=plain",
    )
    assert response.status_code == 200
    assert context["styleguide_active_theme"] == "plain"
    assert "template_base_dir" not in request.session


@pytest.mark.django_db
def test_styleguide_uses_session_theme(settings, rf, site, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})

    response, _request, context = _call_styleguide_with_stubbed_content(
        monkeypatch,
        rf,
        reverse("cast:styleguide"),
        session_theme="plain",
    )
    assert response.status_code == 200
    assert context["styleguide_active_theme"] == "plain"


@pytest.mark.django_db
def test_styleguide_invalid_theme_uses_current(settings, rf, site, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})

    response, _request, context = _call_styleguide_with_stubbed_content(
        monkeypatch,
        rf,
        f"{reverse('cast:styleguide')}?theme=not-a-theme",
    )
    assert response.status_code == 200
    assert context["styleguide_active_theme"] == "bootstrap4"


@pytest.mark.django_db
def test_styleguide_missing_templates_fallback_warning(settings, rf, site, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    settings.CAST_CUSTOM_THEMES = [("custom_theme", "Custom Theme")]
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})

    response, _request, context = _call_styleguide_with_stubbed_content(
        monkeypatch,
        rf,
        f"{reverse('cast:styleguide')}?theme=custom_theme",
    )
    assert response.status_code == 200
    assert context["styleguide_active_theme"] == "bootstrap4"
    warning = context["styleguide_warning"]
    assert warning is not None
    assert "custom_theme" in warning


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_creates_site_when_missing(settings, admin_client):
    settings.CAST_ENABLE_STYLEGUIDE = True
    from wagtail.models import Site

    Site.objects.all().delete()

    response = admin_client.get(reverse("cast:styleguide"))
    assert response.status_code == 200
    assert Site.objects.exists()


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_repairs_episode_audio(settings, admin_client, site):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})

    response = admin_client.get(reverse("cast:styleguide"))
    assert response.status_code == 200

    from cast.models import Episode

    episode = Episode.objects.filter(slug="styleguide-episode-1").first()
    assert episode is not None
    episode.podcast_audio = None
    episode.save()

    response_second = admin_client.get(reverse("cast:styleguide"))
    assert response_second.status_code == 200

    episode.refresh_from_db()
    assert episode.podcast_audio is not None


@pytest.mark.django_db
def test_styleguide_current_site_theme_prefers_session(rf):
    request = rf.get("/styleguide/")
    middleware = SessionMiddleware(lambda req: None)
    middleware.process_request(request)
    request.session["template_base_dir"] = "plain"
    request.session.save()

    theme = themes._current_site_theme(request, {"bootstrap4", "plain"})
    assert theme == "plain"


@pytest.mark.django_db
def test_styleguide_current_site_theme_ignores_invalid_session(rf, site):
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})
    request = rf.get("/styleguide/")
    middleware = SessionMiddleware(lambda req: None)
    middleware.process_request(request)
    request.session["template_base_dir"] = "invalid"
    request.session.save()

    theme = themes._current_site_theme(request, {"bootstrap4", "plain"})
    assert theme == "plain"


@pytest.mark.django_db
def test_styleguide_current_site_theme_without_session_uses_site_setting(rf, site):
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "plain"})
    request = rf.get("/styleguide/")

    theme = themes._current_site_theme(request, {"bootstrap4", "plain"})
    assert theme == "plain"


def test_styleguide_find_fallback_theme_prefers_bootstrap5(monkeypatch):
    def fake_exists(theme_slug):
        return theme_slug in {"bootstrap5", "bootstrap4"}

    monkeypatch.setattr(themes, "_styleguide_template_exists", fake_exists)
    assert themes._find_fallback_theme({"bootstrap5", "bootstrap4", "plain"}) == "bootstrap5"


def test_styleguide_find_fallback_theme_prefers_defaults(monkeypatch):
    def fake_exists(theme_slug):
        return theme_slug == "bootstrap4"

    monkeypatch.setattr(themes, "_styleguide_template_exists", fake_exists)
    assert themes._find_fallback_theme({"bootstrap4", "plain"}) == "bootstrap4"


def test_styleguide_find_fallback_theme_uses_available(monkeypatch):
    def fake_exists(theme_slug):
        return theme_slug == "custom"

    monkeypatch.setattr(themes, "_styleguide_template_exists", fake_exists)
    assert themes._find_fallback_theme({"custom"}) == "custom"


def test_styleguide_find_fallback_theme_raises_without_templates(monkeypatch):
    monkeypatch.setattr(themes, "_styleguide_template_exists", lambda _slug: False)
    with pytest.raises(Http404):
        themes._find_fallback_theme({"custom"})


def test_styleguide_warns_when_requested_theme_missing(monkeypatch, rf):
    def fake_exists(theme_slug):
        return theme_slug == "bootstrap4"

    monkeypatch.setattr(themes, "_styleguide_template_exists", fake_exists)

    request = rf.get("/styleguide/?theme=plain")
    theme = themes.resolve_styleguide_theme(request)

    assert theme.active == "bootstrap4"
    assert theme.warning is not None


def test_styleguide_missing_templates_without_warning(monkeypatch, rf):
    calls = {"count": 0}

    def fake_exists(theme_slug):
        calls["count"] += 1
        if calls["count"] == 1:
            return False
        return theme_slug == "bootstrap4"

    monkeypatch.setattr(themes, "_styleguide_template_exists", fake_exists)

    request = rf.get("/styleguide/?theme=bootstrap4")
    theme = themes.resolve_styleguide_theme(request)

    assert theme.active == "bootstrap4"
    assert theme.warning is None


@pytest.mark.django_db
@pytest.mark.slow
def test_styleguide_resets_invalid_blog_and_podcast_themes(settings, admin_client, site, user):
    settings.CAST_ENABLE_STYLEGUIDE = True
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": "bootstrap4"})
    existing_blog = Blog.objects.filter(slug=STYLEGUIDE_BLOG_SLUG).first()
    if existing_blog is not None:
        existing_blog.delete()
    existing_podcast = Podcast.objects.filter(slug=STYLEGUIDE_PODCAST_SLUG).first()
    if existing_podcast is not None:
        existing_podcast.delete()

    blog = Blog(
        title="Styleguide Blog",
        slug=STYLEGUIDE_BLOG_SLUG,
        owner=user,
        template_base_dir=themes.default_styleguide_theme(),
    )
    site.root_page.add_child(instance=blog)
    Blog.objects.filter(pk=blog.pk).update(template_base_dir="invalid")
    blog.refresh_from_db()
    blog.unpublish()

    podcast = Podcast(
        title="Styleguide Podcast",
        slug=STYLEGUIDE_PODCAST_SLUG,
        owner=user,
        template_base_dir=themes.default_styleguide_theme(),
    )
    site.root_page.add_child(instance=podcast)
    Podcast.objects.filter(pk=podcast.pk).update(template_base_dir="invalid")

    response = admin_client.get(reverse("cast:styleguide"))
    assert response.status_code == 200

    blog.refresh_from_db()
    podcast.refresh_from_db()
    assert blog.template_base_dir == themes.default_styleguide_theme()
    assert blog.live is True
    assert podcast.template_base_dir == themes.default_styleguide_theme()


def test_styleguide_without_auth_middleware_redirects_to_login(settings, rf):
    settings.CAST_ENABLE_STYLEGUIDE = True
    response = styleguide_view.styleguide(rf.get(reverse("cast:styleguide")))
    assert response.status_code == 302


def test_styleguide_view_opts_out_of_atomic_requests():
    assert getattr(styleguide_view.styleguide, "_non_atomic_requests", set()) == {"default"}


@pytest.mark.django_db
@pytest.mark.slow
def test_settings_of_the_removed_remote_media_have_no_effect(settings, admin_client, site, monkeypatch):
    """Sites may still set them: the styleguide renders its own media and opens no connection."""
    settings.CAST_ENABLE_DEV_TOOLS = True
    settings.CAST_STYLEGUIDE_REMOTE_MEDIA = True
    settings.CAST_STYLEGUIDE_IMAGE_SOURCE_URLS = ["https://example.com/gallery"]
    settings.CAST_STYLEGUIDE_VIDEO_SOURCE_URL = "https://example.com/video"
    settings.CAST_STYLEGUIDE_PODCAST_SOURCE_URL = "https://example.com/podcast"
    settings.CAST_STYLEGUIDE_TRANSCRIPT_SOURCE_URL = "https://example.com/podcast/transcript"
    settings.CAST_STYLEGUIDE_REMOTE_ALLOWED_ORIGINS = ["https://media.example.com"]
    settings.CAST_STYLEGUIDE_REMOTE_ALLOW_PRIVATE = True
    settings.CAST_STYLEGUIDE_REMOTE_TIMEOUT = 8
    settings.CAST_STYLEGUIDE_IMAGE_LIMIT = 6
    settings.CAST_STYLEGUIDE_TRANSCRIPT_MAX_SEGMENTS = 12
    settings.CAST_STYLEGUIDE_GALLERY_CHUNK_SIZE = 6
    lookups = []
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: lookups.append(args) or [])

    response = admin_client.get(reverse("cast:styleguide") + "?theme=plain")

    assert response.status_code == 200
    assert lookups == []
    assert "example.com" not in response.context["styleguide_video"].original.url
    assert response.context["styleguide_transcript"] == seed._styleguide_transcript_data()
