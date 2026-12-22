"""Create and refresh the demo blog, podcast, media and comments of the styleguide."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from wagtail.images.models import Image
from wagtail.models import Page, Site

from cast import appsettings
from cast.devdata import (
    add_audio_to_body,
    add_gallery_to_body,
    add_image_to_body,
    create_audio,
    create_gallery,
    create_image,
    create_mp4_file,
    create_python_body,
    create_user,
    create_video,
)
from cast.media_derivation import save_transcript_with_derivations
from cast.models import (
    Audio,
    Blog,
    Episode,
    Gallery,
    Podcast,
    Post,
    Transcript,
    Video,
    get_or_create_gallery,
    get_template_base_dir_choices,
)
from cast.post_media import prepare_post_media

from . import remote_media, themes
from .remote_media import StyleguideRemoteMedia

STYLEGUIDE_BLOG_SLUG = "styleguide-blog"
STYLEGUIDE_PODCAST_SLUG = "styleguide-podcast"
STYLEGUIDE_POST_SLUG_PREFIX = "styleguide-post"
STYLEGUIDE_EPISODE_SLUG = "styleguide-episode-1"
STYLEGUIDE_USER_NAME = "styleguide"


@dataclass(frozen=True)
class StyleguideMedia:
    audio: Audio
    gallery: Gallery
    image: Image
    video: Video


@dataclass(frozen=True)
class StyleguideSeedData:
    blog: Blog
    media: StyleguideMedia
    galleries: list[Gallery]
    posts: list[Post]
    podcast: Podcast
    episode: Episode
    transcript: dict[str, Any]
    video_url: str | None = None
    video_poster_url: str | None = None


@dataclass(frozen=True)
class StyleguideAssets:
    user: User
    remote_media: StyleguideRemoteMedia
    galleries: list[Gallery]
    media: StyleguideMedia


@contextmanager
def reference_seed_writer() -> Iterator[None]:
    """Reserve the stable Wagtail root before reading Site or seed pages.

    A no-op UPDATE locks the root row on PostgreSQL and obtains SQLite's
    writer reservation before a read snapshot can be established.
    """
    with transaction.atomic():
        Page.objects.filter(depth=1).update(numchild=F("numchild"))
        yield


def prepare_styleguide_assets() -> StyleguideAssets:
    """Create media before a command replaces any existing reference pages.

    Storage writes are not transactional; the caller owns the database transaction.
    """
    with reference_seed_writer():
        user = create_user(name=STYLEGUIDE_USER_NAME, password=STYLEGUIDE_USER_NAME)
        user = _harden_styleguide_user(user)

    remote = remote_media.fetch_styleguide_remote_media(user)
    galleries = _create_styleguide_galleries(remote.gallery_images, user)
    media = _create_styleguide_media(
        audio=remote.audio,
        gallery=galleries[0] if galleries else None,
        gallery_images=remote.gallery_images,
        user=user,
    )
    return StyleguideAssets(user, remote, galleries, media)


def ensure_styleguide_seed_data(*, assets: StyleguideAssets | None = None) -> StyleguideSeedData:
    assets = assets or prepare_styleguide_assets()
    with reference_seed_writer():
        return _seed_styleguide_pages(assets)


def _seed_styleguide_pages(assets: StyleguideAssets) -> StyleguideSeedData:
    site = _ensure_site()
    user, remote, galleries, media = assets.user, assets.remote_media, assets.galleries, assets.media
    blog = _ensure_blog(site, user)
    posts = _ensure_posts(blog, user, media, galleries)
    _ensure_styleguide_tags_and_categories(posts)

    podcast = _ensure_podcast(site, user)
    episode, transcript = _ensure_episode(
        podcast,
        user,
        media,
        galleries,
        remote.transcript_data,
    )
    _ensure_podlove_transcript(media.audio, transcript)
    if posts:
        for post in posts:
            _ensure_styleguide_comments(post, site=site, user=user)
    cover_image = remote.cover_image or media.image
    _apply_styleguide_cover_images(
        blog=blog,
        podcast=podcast,
        posts=posts,
        episode=episode,
        image=cover_image,
    )

    return StyleguideSeedData(
        blog=blog,
        media=media,
        galleries=galleries,
        posts=posts,
        podcast=podcast,
        episode=episode,
        transcript=transcript,
        video_url=remote.video_url,
        video_poster_url=remote.video_poster_url,
    )


def _harden_styleguide_user(user: User) -> User:
    update_fields = []
    if user.has_usable_password():
        user.set_unusable_password()
        update_fields.append("password")
    if user.is_active:
        user.is_active = False
        update_fields.append("is_active")
    if update_fields:
        user.save(update_fields=update_fields)

    moderators = Group.objects.filter(name="Moderators")
    if moderators.exists():
        user.groups.remove(*moderators)
    return user


def _ensure_site() -> Site:
    site = Site.objects.first()
    if site is not None:
        return site
    root_page = Page.get_first_root_node()
    return Site.objects.create(hostname="localhost", port=80, root_page=root_page, is_default_site=True)


def _ensure_blog(site: Site, user: User) -> Blog:
    default_theme = themes.default_styleguide_theme()
    blog = Blog.objects.child_of(site.root_page).filter(slug=STYLEGUIDE_BLOG_SLUG).first()
    if blog is None:
        blog = Blog(
            title="Styleguide Blog",
            slug=STYLEGUIDE_BLOG_SLUG,
            owner=user,
            template_base_dir=default_theme,
        )
        site.root_page.add_child(instance=blog)
        blog = _ensure_live(blog)
    else:
        available = {slug for slug, _name in get_template_base_dir_choices()}
        if not blog.template_base_dir or blog.template_base_dir not in available:
            blog.template_base_dir = default_theme
            blog.save()
        blog = _ensure_live(blog)

    return blog


def _styleguide_post_date(now: datetime, months_back: int) -> datetime:
    """Return a datetime N calendar months before *now*, guaranteeing distinct months."""
    from calendar import monthrange

    year, month_zero = divmod(now.year * 12 + now.month - 1 - months_back, 12)
    month = month_zero + 1
    return now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))


def _ensure_posts(
    blog: Blog,
    user: User,
    media: StyleguideMedia,
    galleries: list[Gallery],
) -> list[Post]:
    posts = []
    post_count = _styleguide_post_count()
    now = timezone.now()
    for index in range(1, post_count + 1):
        slug = f"{STYLEGUIDE_POST_SLUG_PREFIX}-{index}"
        post = Post.objects.child_of(blog).filter(slug=slug).first()
        include_media = index == 1
        body = _build_styleguide_body(
            media=media if include_media else None,
            include_media=include_media,
            galleries=galleries,
        )
        serialized_body = json.dumps(body)
        # Spread posts across different calendar months for rich date facets
        post_date = _styleguide_post_date(now, index - 1)
        if post is None:
            post = Post(
                title=f"Styleguide Post {index}",
                slug=slug,
                owner=user,
                body=serialized_body,
                visible_date=post_date,
                first_published_at=post_date,
            )
            blog.add_child(instance=post)
        else:
            needs_save = False
            if include_media and _styleguide_should_refresh_body(post, serialized_body):
                post.body = serialized_body
                needs_save = True
            if post.visible_date.strftime("%Y-%m") != post_date.strftime("%Y-%m"):
                post.visible_date = post_date
                needs_save = True
            if needs_save:
                post.save()
        post = _ensure_live(post)
        prepare_post_media(post)
        posts.append(Post.objects.get(pk=post.pk).specific)
    return posts


def _ensure_styleguide_tags_and_categories(posts: list[Post]) -> None:
    """Assign tags and categories to styleguide posts for rich filter facets."""
    from cast.models.snippets import PostCategory

    tag_names = ["python", "django", "wagtail", "tutorial"]
    category_data = [
        ("Today I Learned", "til"),
        ("WeekNotes", "weeknotes"),
    ]

    # Ensure categories exist
    categories = []
    for name, slug in category_data:
        cat, _ = PostCategory.objects.get_or_create(slug=slug, defaults={"name": name})
        categories.append(cat)

    for index, post in enumerate(posts):
        # Assign tags: first post gets 2 tags, others get 1 each (rotating)
        if index == 0:
            post.tags.add(tag_names[0], tag_names[1])
        else:
            post.tags.add(tag_names[index % len(tag_names)])
        # Assign categories: alternate between the two categories
        category = categories[index % len(categories)]
        if not post.categories.filter(pk=category.pk).exists():
            post.categories.add(category)
        post.save()


def _ensure_podcast(site: Site, user: User) -> Podcast:
    default_theme = themes.default_styleguide_theme()
    podcast = Podcast.objects.child_of(site.root_page).filter(slug=STYLEGUIDE_PODCAST_SLUG).first()
    if podcast is None:
        podcast = Podcast(
            title="Styleguide Podcast",
            slug=STYLEGUIDE_PODCAST_SLUG,
            owner=user,
            template_base_dir=default_theme,
        )
        site.root_page.add_child(instance=podcast)
        podcast = _ensure_live(podcast)
    else:
        available = {slug for slug, _name in get_template_base_dir_choices()}
        if not podcast.template_base_dir or podcast.template_base_dir not in available:
            podcast.template_base_dir = default_theme
            podcast.save()
        podcast = _ensure_live(podcast)
    return podcast


def _ensure_episode(
    podcast: Podcast,
    user: User,
    media: StyleguideMedia,
    galleries: list[Gallery],
    transcript_seed: dict[str, Any] | None,
) -> tuple[Episode, dict[str, Any]]:
    transcript_seed = transcript_seed or _styleguide_transcript_data()
    if galleries and len(galleries) > 1:
        galleries_for_body = galleries[1:]
    else:
        galleries_for_body = galleries
    episode = Episode.objects.child_of(podcast).filter(slug=STYLEGUIDE_EPISODE_SLUG).first()
    if episode is None:
        audio = media.audio
        transcript_data = transcript_seed
        _ensure_podlove_transcript(audio, transcript_data)
        body = _build_styleguide_body(
            media=media,
            include_media=True,
            galleries=galleries_for_body or [media.gallery],
        )
        episode = Episode(
            title="Styleguide Episode",
            slug=STYLEGUIDE_EPISODE_SLUG,
            owner=user,
            body=json.dumps(body),
            podcast_audio=audio,
            first_published_at=timezone.now(),
        )
        podcast.add_child(instance=episode)
    else:
        episode = episode.specific
        audio = episode.podcast_audio
        if audio is None:
            audio = media.audio
            episode.podcast_audio = audio
            episode.save()
        serialized_body = json.dumps(
            _build_styleguide_body(
                media=media,
                include_media=True,
                galleries=galleries_for_body or [media.gallery],
            )
        )
        if _styleguide_should_refresh_body(episode, serialized_body):
            episode.body = serialized_body
            episode.save()
        transcript = _ensure_podlove_transcript(audio, transcript_seed)
        # Transcript may exist without podlove data; fall back to the seed payload for rendering.
        transcript_data = transcript.podlove_data or transcript_seed
    episode = _ensure_live(episode)
    prepare_post_media(episode)
    return Episode.objects.get(pk=episode.pk).specific, transcript_data


def _ensure_cover_image(page: Page, image: Image, alt_text: str) -> None:
    if not hasattr(page, "cover_image"):
        return
    if getattr(page, "cover_image_id", None) == image.pk and getattr(page, "cover_alt_text", "") == alt_text:
        return
    page.cover_image = image
    page.cover_alt_text = alt_text
    page.save()


def _apply_styleguide_cover_images(
    *,
    blog: Blog,
    podcast: Podcast,
    posts: list[Post],
    episode: Episode,
    image: Image,
) -> None:
    alt_text = "Styleguide cover"
    _ensure_cover_image(blog, image, alt_text)
    _ensure_cover_image(podcast, image, alt_text)
    if posts:
        _ensure_cover_image(posts[0], image, alt_text)
    _ensure_cover_image(episode, image, alt_text)


def _ensure_live(page: Page) -> Page:
    if not page.live:
        page.save_revision().publish()
        page.refresh_from_db()
    return page.specific


def _styleguide_post_count() -> int:
    pagination_size = int(appsettings.POST_LIST_PAGINATION)
    return max(12, pagination_size + 1)


def _create_styleguide_galleries(images: list[Image] | None, user: User) -> list[Gallery]:
    galleries: list[Gallery] = []
    if images:
        image_ids = [image.pk for image in images if image and image.pk]
        images_by_id = {image.pk: image for image in Image.objects.filter(pk__in=image_ids)}
        ordered_images = [images_by_id[image_id] for image_id in image_ids if image_id in images_by_id]
        chunk_size = int(appsettings.CAST_STYLEGUIDE_GALLERY_CHUNK_SIZE)
        for start in range(0, len(ordered_images), chunk_size):
            chunk = ordered_images[start : start + chunk_size]
            if not chunk:  # pragma: no cover
                continue
            gallery = get_or_create_gallery([image.pk for image in chunk]) or create_gallery(images=chunk)
            galleries.append(gallery)
    if not galleries:
        for _ in range(2):
            gallery_images = [create_image() for _ in range(4)]
            gallery = create_gallery(images=gallery_images)
            galleries.append(gallery)
    return galleries


def _styleguide_should_refresh_body(page: Page, serialized_body: str) -> bool:
    try:
        current_data = page.body.stream_data  # type: ignore[attr-defined]
    except Exception:
        return True
    try:
        desired_data = json.loads(serialized_body)
    except json.JSONDecodeError:
        return True
    return current_data != desired_data


def _create_styleguide_media(
    *,
    audio: Audio | None = None,
    gallery: Gallery | None = None,
    gallery_images: list[Image] | None = None,
    user: Any = None,
) -> StyleguideMedia:
    if gallery is None:
        if gallery_images is None or len(gallery_images) == 0:
            gallery_images = [create_image() for _ in range(3)]
        image = gallery_images[0] if gallery_images else create_image()
        gallery = get_or_create_gallery([image.pk for image in gallery_images]) or create_gallery(
            images=gallery_images
        )
    else:
        image = gallery.images.first() or create_image()
    mp4_file = create_mp4_file(fixture_name="test_video.mp4")
    video = create_video(mp4_file=mp4_file, user=user)
    if audio is None:
        audio = create_audio(user=user, unique_filenames=True)
    return StyleguideMedia(
        audio=audio,
        gallery=gallery,
        image=image,
        video=video,
    )


def _build_styleguide_body(
    *,
    media: StyleguideMedia | None,
    include_media: bool,
    galleries: list[Gallery],
) -> list[dict[str, Any]]:
    body = create_python_body()
    overview = body[0]["value"]
    overview.append({"type": "paragraph", "value": "<p>Sample paragraph text for layout preview.</p>"})
    overview.append({"type": "paragraph", "value": "<p>Paragraph before media blocks to show spacing.</p>"})
    overview.append(
        {
            "type": "paragraph",
            "value": "<p>Longer paragraph to test spacing between text and media. It should wrap across multiple lines so margins, line height, and rhythm become obvious in the layout. This is intentionally verbose, mimicking a real paragraph from a post where the text has enough length to show how it sits next to images and galleries, and whether the typography feels balanced.</p>",
        }
    )
    overview.append({"type": "code", "value": {"language": "python", "source": "print('hello styleguide')"}})
    overview.append(
        {
            "type": "code",
            "value": {"language": "javascript", "source": "console.log('hello styleguide');"},
        }
    )
    if include_media and media is not None:
        body = add_image_to_body(body=body, image=media.image)
        overview.append(
            {
                "type": "paragraph",
                "value": "<p>This is a deliberately long paragraph placed between the single image and the gallery to stress test spacing, typography, and line wrapping. It should run for several lines on a wide screen and even more on a phone, so the rhythm of the text becomes obvious and any awkward gaps between blocks are easy to spot. The goal is to simulate a realistic post where a paragraph might introduce a photo, then continue with a bit of context before the next set of images appears. As you read, notice whether the paragraph feels visually attached to the image above it or whether it drifts too far away, and whether the spacing below feels tight or generous. Look at how the line length behaves, where the words break, how the punctuation sits near the margins, and whether the paragraph feels balanced across the column. The copy is intentionally verbose to create a dense block that reveals subtle spacing problems, such as margins that are too small for comfortable reading or too large for a cohesive narrative. It also helps reveal whether the theme’s default paragraph spacing creates a clear transition from narrative text into a denser media cluster, and whether the overall pacing feels calm or jittery as the reader scrolls. If the layout feels uneven, this is the spot where you should see it first.</p>",
            }
        )
        galleries_to_render = (galleries or [media.gallery])[: _styleguide_body_gallery_limit()]
        for index, gallery in enumerate(galleries_to_render, start=1):
            body = add_gallery_to_body(body=body, gallery=gallery)
            overview.append(
                {
                    "type": "paragraph",
                    "value": f"<p>Paragraph after gallery {index} to surface spacing issues. This should be long enough to wrap and show how paragraphs flow after a media block in real posts. Add a few more sentences here to create real line breaks and to highlight whether the spacing between the gallery and the next text block feels too tight or too loose.</p>",
                }
            )
            overview.append(
                {
                    "type": "paragraph",
                    "value": "<p>Second paragraph after the gallery. It adds more vertical rhythm and helps spot spacing inconsistencies between consecutive text blocks. This one is deliberately long as well, simulating the kind of copy found in real posts, with enough length to force multiple lines and make the spacing between paragraphs easy to judge.</p>",
                }
            )
        body = add_audio_to_body(body=body, audio=media.audio)
        overview.append({"type": "paragraph", "value": "<p>Paragraph after audio for rhythm and balance.</p>"})

    detail = body[1]["value"]
    detail.append({"type": "paragraph", "value": "<p>Detail section content for long-form layouts.</p>"})
    return body


def _styleguide_transcript_data() -> dict[str, Any]:
    return {
        "version": 1,
        "transcripts": [
            {
                "start": "00:00:00.000",
                "end": "00:00:05.000",
                "speaker": "Host",
                "voice": "",
                "text": "Welcome to the styleguide transcript preview.",
            },
            {
                "start": "00:00:05.000",
                "end": "00:00:09.500",
                "speaker": "Guest",
                "voice": "",
                "text": "This snippet shows how transcript segments render.",
            },
        ],
    }


def _styleguide_body_gallery_limit() -> int:
    return int(appsettings.CAST_STYLEGUIDE_BODY_GALLERY_LIMIT)


def _ensure_podlove_transcript(audio: Audio, data: dict[str, Any]) -> Transcript:
    transcript = Transcript.objects.filter(audio=audio).first()
    if transcript is None:
        transcript = Transcript.objects.create(audio=audio)
    if not transcript.podlove or transcript.podlove_data != data:
        podlove_content = json.dumps(data, indent=2)
        transcript.podlove.save("podlove.json", ContentFile(podlove_content), save=False)
        save_transcript_with_derivations(transcript)
    return transcript


def _ensure_styleguide_comments(post: Post, *, site: Site, user: User) -> None:
    if not post.get_comments_are_enabled(post.blog):
        return

    from django.contrib.sites.models import Site as DjangoSite
    from django_comments import get_model as get_comment_model

    comment_model = get_comment_model()
    ctype = ContentType.objects.get_for_model(post)
    site_id = getattr(settings, "SITE_ID", 1) or 1
    domain = getattr(site, "hostname", None) or "localhost"
    django_site, _created = DjangoSite.objects.get_or_create(
        id=site_id,
        defaults={"domain": domain, "name": domain},
    )

    field_names = {field.name for field in comment_model._meta.fields}
    parent_field = None
    if "parent" in field_names:
        parent_field = "parent"
    elif "parent_id" in field_names:
        parent_field = "parent_id"
    parent_text = (
        "This is a seeded styleguide comment to preview spacing, tone, and typography. "
        "It is intentionally longer to mimic a real reader response and to reveal how comment blocks wrap "
        "and breathe across multiple lines. The extra sentences stress-test alignment, line height, and "
        "indentation in a way short blurbs never will, especially on narrow screens. Ideally, the rhythm "
        "feels relaxed without becoming sparse, and the visual weight of the metadata stays balanced with "
        "the body copy."
    )
    reply_text = (
        "Threaded reply to show hierarchy and indentation. "
        "It should look distinct from the parent while keeping a clear visual connection. "
        "This added line helps preview how replies stack when the text is not just a single sentence."
    )

    existing = (
        comment_model.objects.filter(content_type=ctype, object_pk=str(post.pk), user=user)
        .order_by("submit_date", "pk")
        .all()
    )
    existing_comments = list(existing[:5])
    if existing_comments:
        parent = existing_comments[0]
        parent_updates = []
        if getattr(parent, "comment", "") != parent_text:
            parent.comment = parent_text
            parent_updates.append("comment")
        if "is_public" in field_names and getattr(parent, "is_public", True) is False:
            parent.is_public = True
            parent_updates.append("is_public")
        if "is_removed" in field_names and getattr(parent, "is_removed", False) is True:
            parent.is_removed = False
            parent_updates.append("is_removed")
        if parent_updates:
            parent.save(update_fields=parent_updates)

        reply = None
        if parent_field:
            for candidate in existing_comments[1:]:
                candidate_parent = getattr(candidate, parent_field, None)
                if candidate_parent == parent or getattr(candidate_parent, "pk", None) == parent.pk:
                    reply = candidate
                    break
        elif len(existing_comments) > 1:
            reply = existing_comments[1]

        if reply is not None:
            reply_updates = []
            if getattr(reply, "comment", "") != reply_text:
                reply.comment = reply_text
                reply_updates.append("comment")
            if "is_public" in field_names and getattr(reply, "is_public", True) is False:
                reply.is_public = True
                reply_updates.append("is_public")
            if "is_removed" in field_names and getattr(reply, "is_removed", False) is True:
                reply.is_removed = False
                reply_updates.append("is_removed")
            if reply_updates:
                reply.save(update_fields=reply_updates)
        return

    username = str(user.get_username())
    base_kwargs = {
        "content_type": ctype,
        "object_pk": str(post.pk),
        "site": django_site,
        "user": user,
        "user_name": username,
        "user_email": f"{username}@example.com",
        "comment": parent_text,
        "submit_date": timezone.now(),
    }
    if "is_public" in field_names:
        base_kwargs["is_public"] = True
    if "is_removed" in field_names:
        base_kwargs["is_removed"] = False

    parent = comment_model.objects.create(**base_kwargs)

    if parent_field:
        reply_kwargs = dict(base_kwargs)
        reply_kwargs.update(
            {
                "comment": reply_text,
                "submit_date": timezone.now(),
            }
        )
        reply_kwargs[parent_field] = parent
        comment_model.objects.create(**reply_kwargs)
