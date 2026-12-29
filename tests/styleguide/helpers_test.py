import json
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse

from cast.devdata import create_audio, create_gallery, create_image, create_user
from cast.management.commands import styleguide_prefetch
from cast.styleguide import preview, seed


def _find_block_types(value, target_type: str) -> bool:
    if isinstance(value, dict):
        if value.get("type") == target_type:
            return True
        return any(_find_block_types(child, target_type) for child in value.values())
    if isinstance(value, list):
        return any(_find_block_types(child, target_type) for child in value)
    return False


def test_styleguide_should_refresh_body_variants():
    class Body:
        def __init__(self, data):
            self.stream_data = data

    class PageWithBody:
        def __init__(self, data):
            self.body = Body(data)

    class PageWithoutBody:
        pass

    assert seed._styleguide_should_refresh_body(PageWithoutBody(), "[]") is True
    assert seed._styleguide_should_refresh_body(PageWithBody([]), "not-json") is True
    assert seed._styleguide_should_refresh_body(PageWithBody(["a"]), json.dumps(["a"])) is False
    assert seed._styleguide_should_refresh_body(PageWithBody(["a"]), json.dumps(["b"])) is True


@pytest.mark.django_db
def test_styleguide_build_body_with_and_without_media():
    user = create_user(name="body-user", password="body-user")
    media = seed._create_styleguide_media(seed._create_styleguide_galleries()[0], user)

    body = seed._build_styleguide_body(
        media=media,
        include_media=True,
        galleries=[media.gallery],
    )
    assert _find_block_types(body, "audio")
    assert not _find_block_types(body, "video")

    body_no_media = seed._build_styleguide_body(
        media=None,
        include_media=False,
        galleries=[media.gallery],
    )
    assert not _find_block_types(body_no_media, "audio")


def test_styleguide_transcript_excerpt(settings):
    settings.CAST_STYLEGUIDE_TRANSCRIPT_EXCERPT_SEGMENTS = 1
    data = {"transcripts": [1, 2, 3], "version": 1}
    excerpt = preview._styleguide_transcript_excerpt(data)
    assert excerpt["transcripts"] == [1]


@pytest.mark.django_db
def test_styleguide_ensure_cover_image_branches():
    image = create_image()

    class DummyPage:
        def __init__(self):
            self.cover_image = None
            self.cover_alt_text = ""
            self.saved = False

        @property
        def cover_image_id(self):
            return self.cover_image.pk if self.cover_image else None

        def save(self):
            self.saved = True

    class NoCover:
        def __init__(self):
            self.saved = False

        def save(self):
            self.saved = True

    no_cover = NoCover()
    seed._ensure_cover_image(no_cover, image, "alt")
    assert no_cover.saved is False

    page = DummyPage()
    seed._ensure_cover_image(page, image, "alt")
    assert page.cover_image.pk == image.pk
    assert page.cover_alt_text == "alt"
    assert page.saved is True

    page.saved = False
    seed._ensure_cover_image(page, image, "alt")
    assert page.saved is False


@pytest.mark.django_db
def test_styleguide_apply_cover_images_with_and_without_posts():
    image = create_image()

    class DummyPage:
        def __init__(self):
            self.cover_image = None
            self.cover_alt_text = ""
            self.saved = False

        @property
        def cover_image_id(self):
            return self.cover_image.pk if self.cover_image else None

        def save(self):
            self.saved = True

    blog = DummyPage()
    podcast = DummyPage()
    episode = DummyPage()
    post = DummyPage()

    seed._apply_styleguide_cover_images(
        blog=blog,
        podcast=podcast,
        posts=[],
        episode=episode,
        image=image,
    )
    assert blog.saved is True
    assert podcast.saved is True
    assert episode.saved is True

    post.saved = False
    seed._apply_styleguide_cover_images(
        blog=blog,
        podcast=podcast,
        posts=[post],
        episode=episode,
        image=image,
    )
    assert post.saved is True


@pytest.mark.django_db
def test_styleguide_ensure_podlove_transcript_updates():
    user = create_user(name="podlove-user", password="podlove-user")
    audio = create_audio(user=user, unique_filenames=True)
    data = seed._styleguide_transcript_data()
    transcript = seed._ensure_podlove_transcript(audio, data)
    assert transcript.podlove is not None

    transcript_again = seed._ensure_podlove_transcript(audio, data)
    assert transcript_again.pk == transcript.pk


@pytest.mark.django_db
def test_styleguide_gallery_repository_and_blocks(monkeypatch):
    image = create_image()
    repository = SimpleNamespace(renditions_for_posts={})
    created = {}

    def fake_missing(_images):
        return [], ["missing"]

    def fake_create_missing(missing):
        created["missing"] = missing

    monkeypatch.setattr(preview, "get_obsolete_and_missing_rendition_strings", fake_missing)
    monkeypatch.setattr(preview, "create_missing_renditions_for_images", fake_create_missing)

    preview._styleguide_gallery_repository(repository, [image], ensure_renditions=True)
    assert created["missing"] == ["missing"]

    preview._styleguide_gallery_repository(repository, [image], ensure_renditions=False)

    rendered = []

    def fake_render(**_kwargs):
        rendered.append(_kwargs.get("ensure_renditions"))
        return "<block/>"

    monkeypatch.setattr(preview, "_render_gallery_block", fake_render)
    gallery = create_gallery(images=[image])
    result = preview._ensure_styleguide_gallery_blocks(
        [gallery, gallery],
        repository,
        "bootstrap4",
        limit=None,
    )
    assert len(result) == 2
    assert rendered == [None, None]

    rendered.clear()
    result_limited = preview._ensure_styleguide_gallery_blocks(
        [gallery],
        repository,
        "bootstrap4",
        limit=1,
        ensure_renditions=True,
    )
    assert result_limited == ["<block/>"]
    assert rendered == [True]


@pytest.mark.django_db
def test_styleguide_render_gallery_block_uses_default_renditions(monkeypatch):
    image = create_image()
    repository = SimpleNamespace(renditions_for_posts={})
    called = {}

    def fake_generate():
        called["generated"] = True
        return False

    def fake_gallery_repository(_repo, _images, *, ensure_renditions):
        called["ensure_renditions"] = ensure_renditions
        return SimpleNamespace(renditions_for_posts={})

    class FakeBlock:
        def render(self, _value, context):
            called["context"] = context
            return "<block/>"

    import cast.blocks as blocks

    monkeypatch.setattr(preview, "_styleguide_generate_renditions", fake_generate)
    monkeypatch.setattr(preview, "_styleguide_gallery_repository", fake_gallery_repository)
    monkeypatch.setattr(blocks, "GalleryBlockWithLayout", FakeBlock)

    html = preview._render_gallery_block(
        images=[image],
        repository=repository,
        template_base_dir="bootstrap4",
    )
    assert called["generated"] is True
    assert called["ensure_renditions"] is False
    assert html == "<block/>"


@pytest.mark.django_db
def test_styleguide_gallery_blocks_renders_all_galleries(monkeypatch):
    image = create_image()
    gallery = create_gallery(images=[image])
    second_gallery = create_gallery(images=[create_image()])
    repository = SimpleNamespace(renditions_for_posts={})

    def fake_render(**_kwargs):
        return "<block/>"

    monkeypatch.setattr(preview, "_render_gallery_block", fake_render)
    result = preview._ensure_styleguide_gallery_blocks(
        [gallery, second_gallery],
        repository,
        "bootstrap4",
        limit=None,
    )
    assert len(result) == 2


def test_styleguide_gallery_blocks_handles_empty_galleries():
    repository = SimpleNamespace(renditions_for_posts={})
    result = preview._ensure_styleguide_gallery_blocks(
        [],
        repository,
        "bootstrap4",
        limit=None,
    )
    assert result == []


@pytest.mark.django_db
def test_styleguide_find_media_post_prefers_media(post, audio):
    from tests.factories import PostFactory

    media_post = PostFactory(
        owner=post.owner,
        parent=post.blog,
        title="media post",
        slug="media-post",
        body=post.body,
    )
    media_post.audios.add(audio)
    selected = preview._styleguide_find_media_post([post, media_post], fallback=post)
    assert selected.pk == media_post.pk


@pytest.mark.django_db
def test_styleguide_find_media_post_falls_back(post, post_in_podcast):
    selected = preview._styleguide_find_media_post([post], fallback=post_in_podcast)
    assert selected.pk == post_in_podcast.pk


@pytest.mark.django_db
def test_styleguide_context_uses_seeded_video_and_pagination_object_list(settings):
    settings.CAST_ENABLE_STYLEGUIDE = True
    factory = RequestFactory()
    request = factory.get("/cast/styleguide/")

    data = preview.build_styleguide_data(request)
    data.blog_repository.pagination_context = {"object_list": data.posts[:1]}

    context = preview.styleguide_context(data, request, "plain")
    assert context["styleguide_video"] == data.media.video
    assert context["styleguide_media_post"].pk == data.posts[0].pk


@pytest.mark.django_db
@pytest.mark.parametrize("configured", [False, True])
def test_prefetch_rendition_policy_is_local_to_its_render(admin_client, settings, mocker, configured):
    settings.CAST_ENABLE_STYLEGUIDE = True
    settings.CAST_STYLEGUIDE_GENERATE_RENDITIONS = configured
    inventory = mocker.patch.object(preview, "get_obsolete_and_missing_rendition_strings", return_value=([], []))
    build_data = styleguide_prefetch.build_styleguide_data

    def build_after_web_render(request):
        inventory.reset_mock()
        response = admin_client.get(reverse("cast:styleguide"), {"theme": "plain"})
        assert response.status_code == 200
        assert inventory.called is configured
        assert settings.CAST_STYLEGUIDE_GENERATE_RENDITIONS is configured
        inventory.reset_mock()
        return build_data(request)

    mocker.patch.object(styleguide_prefetch, "build_styleguide_data", side_effect=build_after_web_render)
    call_command("styleguide_prefetch", theme="plain", with_renditions=True)
    assert inventory.called

    call_command("styleguide_prefetch", theme="plain")
    assert inventory.called is configured


@pytest.mark.django_db
def test_styleguide_context_generates_and_refreshes_media_post_renditions(settings, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    factory = RequestFactory()
    request = factory.get("/cast/styleguide/")

    data = preview.build_styleguide_data(request)
    called = {}
    refreshed = {123: ["sentinel"]}

    def fake_create(posts):
        called["posts"] = list(posts)

    monkeypatch.setattr(preview, "create_missing_renditions_for_posts", fake_create)
    monkeypatch.setattr(
        preview.Post,
        "get_all_renditions_from_queryset",
        staticmethod(lambda _posts: refreshed),
    )

    context = preview.styleguide_context(data, request, "plain")
    assert called["posts"] == [context["styleguide_media_post"]]
    assert data.blog_repository.renditions_for_posts[123] == ["sentinel"]


@pytest.mark.django_db
def test_styleguide_context_skips_empty_renditions_refresh(settings, monkeypatch):
    settings.CAST_ENABLE_STYLEGUIDE = True
    factory = RequestFactory()
    request = factory.get("/cast/styleguide/")

    data = preview.build_styleguide_data(request)
    called = {}

    class TrackingDict(dict):
        def update(self, *args, **kwargs):
            called["update"] = True
            return super().update(*args, **kwargs)

    data.blog_repository.renditions_for_posts = TrackingDict(data.blog_repository.renditions_for_posts)

    monkeypatch.setattr(preview, "create_missing_renditions_for_posts", lambda _posts: None)
    monkeypatch.setattr(
        preview.Post,
        "get_all_renditions_from_queryset",
        staticmethod(lambda _posts: {}),
    )

    preview.styleguide_context(data, request, "plain")
    assert "update" not in called
