import logging
import uuid
from collections.abc import Iterable, Iterator
from copy import copy
from typing import TYPE_CHECKING, Any, Optional, Protocol, cast

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.core.validators import MinValueValidator
from django.db import models
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.template.response import SimpleTemplateResponse, TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.utils.encoding import smart_str
from django.utils.translation import gettext_lazy as _
from django_comments import get_model as get_comment_model
from modelcluster.contrib.taggit import ClusterTaggableManager
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from rest_framework.fields import Field
from slugify import slugify
from taggit.models import TaggedItemBase
from wagtail.admin.forms import WagtailAdminPageForm
from wagtail.admin.panels import FieldPanel, InlinePanel, MultiFieldPanel
from wagtail.api import APIField
from wagtail.fields import StreamField
from wagtail.images.models import AbstractRendition, Image, Rendition
from wagtail.models import Page, PageManager, Revision, Site
from wagtail.search import index

from cast import appsettings
from cast.follow_links import get_follow_links
from cast.http_types import HtmxHttpRequest
from cast.player import audio_player_context_flags, first_source
from cast.post_body_blocks import ContentBlock, homepage_content_blocks
from cast.post_media import (
    media_ids_from_body,
    prepare_post_media,
    sync_media_ids as _sync_media_id_changes,
    synchronize_post_media,
)
from cast.presenters import render_post_description
from cast.publication import PublicationRejected, PublicationViolation, episode_audio_violation
from cast.renditions import PODLOVE_POSTER_RENDITION_SPEC, get_rendition_or_none
from cast.robots import apply_blog_robots_header
from cast.teaser import post_teaser
from cast.wagtail_panels import EpisodeFeedStatusPanel, EpisodeTranscriptStatusPanel, VisibleDatePanel

from .image_renditions import ImagesWithType
from .repository import (
    AudioById,
    EpisodeFeedContext,
    ImageById,
    LinkTuples,
    PostDetailContext,
    VideoById,
)
from .theme import TemplateBaseDirectory

if TYPE_CHECKING:
    from .audio import Audio
    from .contributors import EpisodeContributor
    from .index_pages import Blog, ContextDict, Podcast
    from .transcript import Transcript

logger = logging.getLogger(__name__)

VISIBLE_DATE_HELP_TEXT = _(
    "The date shown for this page, also used for sorting. A date in the future does not delay "
    "publication: to publish later, set a schedule in the Status panel. A new page then gets the "
    "date and time of the schedule, unless you change the date here."
)
BODY_HELP_TEXT = _(
    "The overview is shown in the list and on the page itself, the detail section only on the page itself."
)


comment_model = get_comment_model()
user_model = get_user_model()
SOCIAL_COVER_RENDITION_SPEC = "fill-1200x630|format-jpeg|jpegquality-75"


TypeToIdSet = dict[str, set[int]]


def sync_media_ids(from_database: TypeToIdSet, from_body: TypeToIdSet) -> tuple[TypeToIdSet, TypeToIdSet]:
    """Compatibility adapter for :func:`cast.post_media.sync_media_ids`."""
    return _sync_media_id_changes(from_database, from_body)


class PostTag(TaggedItemBase):
    content_object = ParentalKey("Post", related_name="tagged_items", on_delete=models.CASCADE)


class HtmlField(Field):
    """
    A serializer field to render the html of a post. It's used in the wagtail api
    to get the rendered html of the overview and detail of a post. An SPA theme
    like `cast_vue` can then use this html instead of having to render the blocks
    itself.
    """

    def __init__(self, *, render_detail: bool = False, **kwargs: Any) -> None:
        self.render_detail = render_detail
        super().__init__(**kwargs)

    def to_representation(self, post: "Post") -> str:
        """
        Pass the request from context to the post's serve method to be able to
        render the post with the correct theme.
        """
        render_for_feed = True
        request = self.context.get("request")
        if request is not None:
            raw_value = getattr(request, "GET", {}).get("render_for_feed")
            if raw_value is not None:
                render_for_feed = str(raw_value).lower() not in {"0", "false", "no"}
        return render_post_description(
            post,
            request=self.context["request"],
            render_detail=self.render_detail,
            render_for_feed=render_for_feed,
            escape_html=False,
            remove_newlines=False,
        )


class CoverImagePosterField(Field):
    """
    Serializer field that returns an absolute URL for the Podlove poster rendition.
    """

    def to_representation(self, post: "Post") -> str:
        request = self.context.get("request")
        blog = post.blog if hasattr(post, "blog") else None
        return post.get_cover_image_poster_url(request=request, blog=blog)


class HasPostDetails(Protocol):
    post_id: int
    template_base_dir: str
    blog: "Blog"
    root_nav_links: LinkTuples
    comments_are_enabled: bool
    has_audio: bool
    page_url: str
    absolute_page_url: str
    owner_username: str
    blog_url: str
    cover_image_url: str
    cover_alt_text: str
    audio_by_id: AudioById
    video_by_id: VideoById
    image_by_id: ImageById
    episode_contributors: list[Any] | None


class PostForm(WagtailAdminPageForm):
    """Remember whether an editor chose the visible date or left the suggested one."""

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        if cleaned_data.get("visible_date") is None:
            return cleaned_data
        post, field = self.instance, self["visible_date"]
        # Without the hidden initial value of VisibleDatePanel, Django reports a change.
        changed = "visible_date" in self.changed_data
        if post.pk is None:
            post.automatic_visible_date = None if changed else cleaned_data["visible_date"]
            return cleaned_data
        stored = field.field.widget.format_value(field.field.prepare_value(post.visible_date))
        # The input drops the seconds, and an automatic date may have become the
        # date of the schedule since the form was opened.
        if field.data == stored or (post.visible_date_is_automatic and not changed):
            cleaned_data["visible_date"] = post.visible_date
        if changed:
            post.automatic_visible_date = None
        return cleaned_data


class Post(Page):
    class Meta:
        verbose_name = _("post")
        verbose_name_plural = _("posts")
        indexes = [models.Index(fields=["visible_date", "page_ptr"], name="cast_post_feed_boundary_idx")]

    uuid: models.UUIDField = models.UUIDField(default=uuid.uuid4, editable=False)
    visible_date: models.DateTimeField = models.DateTimeField(
        _("visible date"),
        default=timezone.now,
        help_text=_("The visible date of the post which is used for sorting."),
        db_index=True,
    )
    # The visible date that django-cast set itself. Empty if nobody knows where the date came from.
    automatic_visible_date = models.DateTimeField(null=True, editable=False)
    comments_enabled: models.BooleanField = models.BooleanField(
        _("comments enabled"),
        default=True,
        help_text=_("Whether comments are enabled for this post."),
    )
    cover_image: models.ForeignKey[Image | None] = models.ForeignKey(
        Image,
        verbose_name=_("cover image"),
        help_text=_("An optional cover image."),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    cover_alt_text: models.CharField = models.CharField(_("cover alt text"), max_length=255, blank=True, default="")

    images: models.ManyToManyField = models.ManyToManyField(Image, blank=True)  # FIXME mypy are you ok?
    videos: models.ManyToManyField = models.ManyToManyField("cast.Video", blank=True)
    gallery_images: models.ManyToManyField = models.ManyToManyField(Image, blank=True, related_name="+")
    # Unused, see ``Gallery``. The next release removes it.
    galleries: models.ManyToManyField = models.ManyToManyField("cast.Gallery", blank=True)
    audios: models.ManyToManyField = models.ManyToManyField("cast.Audio", blank=True)
    categories = ParentalManyToManyField("cast.PostCategory", verbose_name=_("categories"), blank=True)

    # managers
    tags = ClusterTaggableManager(through=PostTag, blank=True, verbose_name=_("tags"))

    _blog: Optional["Blog"] = None
    _media_lookup: dict[str, dict[int, Any]] | None = None

    # wagtail
    body = StreamField(
        [
            ("overview", ContentBlock(section="overview")),
            ("detail", ContentBlock(section="detail")),
        ],
        verbose_name=_("body"),
        use_json_field=True,
    )

    search_fields = Page.search_fields + [
        index.SearchField("body"),
        index.SearchField("cover_alt_text"),
    ]

    api_fields = [
        APIField("uuid"),
        APIField("visible_date"),
        APIField("comments_are_enabled"),
        APIField("cover_image"),
        APIField("cover_alt_text"),
        APIField("cover_image_poster_url", serializer=CoverImagePosterField(source="*")),
        APIField("body"),
        APIField("html_overview", serializer=HtmlField(source="*", render_detail=False)),
        APIField("html_detail", serializer=HtmlField(source="*", render_detail=True)),
        APIField("comments"),
        APIField("comments_security_data"),
        APIField("podlove_players"),
    ]

    content_panels = Page.content_panels + [
        VisibleDatePanel("visible_date", help_text=VISIBLE_DATE_HELP_TEXT),
        FieldPanel("categories", widget=forms.CheckboxSelectMultiple),
        FieldPanel("tags"),
        MultiFieldPanel(
            [
                FieldPanel("cover_image"),
                FieldPanel("cover_alt_text"),
            ],
            heading=_("Cover Image"),
            classname="collapsed",
            help_text=_(
                "The cover image for this post. It will be used in the feed, "
                "in the twitter card and maybe on the blog index page."
            ),
        ),
        FieldPanel("body", help_text=BODY_HELP_TEXT),
    ]
    parent_page_types = ["cast.Blog", "cast.Podcast"]
    # A copy is a new feed item, so it gets a UUID of its own.
    exclude_fields_in_copy = ["uuid"]
    base_form_class = PostForm

    @property
    def visible_date_is_automatic(self) -> bool:
        """Whether the visible date is still the one that django-cast set, not one that somebody chose."""
        return self.automatic_visible_date is not None and self.visible_date == self.automatic_visible_date

    @property
    def feed_guid(self) -> str:
        """The identity of this post in feeds."""
        return str(self.uuid)

    @property
    def media_model_lookup(self) -> dict[str, type[models.Model]]:
        from .audio import Audio
        from .video import Video

        return {
            "image": Image,
            "video": Video,
            "gallery": Image,
            "audio": Audio,
        }

    @property
    def blog(self) -> "Blog":
        """
        The get_parent() method returns wagtail parent page, which is not
        necessarily a Blog model, but maybe the root page. If it's a Blog
        it has a .blog attribute containing the model which has all the
        attributes like blog.comments_enabled etc.
        """
        if self._blog is None:
            from .index_pages import Blog

            parent = self.get_parent()
            # Wagtail's routing leaves the specific parent behind, which needs no further query.
            self._blog = parent if isinstance(parent, Blog) else parent.blog
        return self._blog

    def get_template_base_dir(self, request: HttpRequest) -> str:
        if self._blog is not None:
            return self._blog.get_template_base_dir(cast(HtmxHttpRequest, request))
        parent = self.get_parent()
        if parent is None:
            return TemplateBaseDirectory.for_request(request).name
        self._blog = parent.blog
        return self._blog.get_template_base_dir(cast(HtmxHttpRequest, request))

    def get_template(
        self,
        request: HttpRequest,
        *args: Any,
        local_template_name: str = "post.html",
        **kwargs: Any,
    ) -> str:
        template_base_dir = kwargs.get("template_base_dir", None)
        if template_base_dir is None:
            template_base_dir = self.get_template_base_dir(request)
        template = f"cast/{template_base_dir}/{local_template_name}"
        return template

    def __str__(self) -> str:
        return self.title

    def get_slug(self) -> str:
        return slugify(self.title)

    @property
    def media_lookup(self) -> dict[str, dict[int, Any]]:
        if self._media_lookup is not None:
            return self._media_lookup
        try:
            return {
                "image": {i.pk: i for i in self.images.all()},
                "video": {v.pk: v for v in self.videos.all()},
                "gallery": {i.pk: i for i in self.gallery_images.all()},
                "audio": {a.pk: a for a in self.audios.all()},
            }
        except ValueError:
            # post ist not yet saved
            pass
        return {}

    @property
    def teaser(self) -> str:
        """Plain-text summary for social meta tags; see :func:`cast.teaser.post_teaser`."""
        return post_teaser(self)

    @property
    def media_attr_lookup(self) -> "ContextDict":
        return {
            "image": self.images,
            "video": self.videos,
            "gallery": self.gallery_images,
            "audio": self.audios,
        }

    @property
    def audio_in_body(self) -> bool:
        audio_blocks = []
        for block in self.body:
            for content_block in block.value:
                if content_block.block_type == "audio":
                    audio_blocks.append(content_block)
        return len(audio_blocks) > 0

    @property
    def has_audio(self) -> bool:
        audios_count = 0
        try:
            audios_count = len(self.audios.all())
        except ValueError:
            # will be raised on wagtail preview because page_ptr is not set
            pass
        if self.audio_in_body or audios_count > 0:
            return True
        else:
            if isinstance(self.specific, Episode):
                return self.specific.podcast_audio is not None
            else:
                return False

    def get_comments_are_enabled(self, blog: "Blog") -> bool:
        return appsettings.CAST_COMMENTS_ENABLED and blog.comments_enabled and self.comments_enabled

    @property
    def comments_are_enabled(self) -> bool:
        repository = getattr(self, "_repository", None)
        if repository is not None and hasattr(repository, "comments_are_enabled"):
            return repository.comments_are_enabled
        return self.get_comments_are_enabled(self.blog)

    @property
    def comments_security_data(self) -> dict[str, str | int]:
        from django_comments.forms import CommentSecurityForm

        from cast.comments.utils import comments_are_open

        if not comments_are_open(self):
            return {}
        form = CommentSecurityForm(self)
        return form.generate_security_data()

    @property
    def page_type(self) -> str:
        """
        cannot use wagtail.api.v2.serializers.TypeField.to_representation easily
        """
        return type(self)._meta.app_label + "." + type(self).__name__  # FIXME butt ugly

    def get_full_url(self, request: HttpRequest | None = None) -> str | None:
        if hasattr(self, "page_url"):
            return self.page_url
        return super().get_full_url(request=request)

    def get_updated_timestamp(self) -> int:
        """Use the last_published_at timestamp if available, otherwise the visible_date."""
        if self.last_published_at is not None:
            return int(self.last_published_at.timestamp())
        else:
            return int(self.visible_date.timestamp())

    @staticmethod
    def get_context_from_repository(context: "ContextDict", repository: HasPostDetails) -> "ContextDict":
        context["template_base_dir"] = repository.template_base_dir
        blog = repository.blog
        context["blog"] = blog
        context["comments_are_enabled"] = repository.comments_are_enabled
        context["root_nav_links"] = repository.root_nav_links
        context["has_audio"] = repository.has_audio
        context.update(audio_player_context_flags(enabled=repository.has_audio))
        context["page_url"] = repository.page_url
        context["absolute_page_url"] = repository.absolute_page_url
        context["owner_username"] = repository.owner_username
        context["blog_url"] = repository.blog_url
        context["cover_image_url"] = repository.cover_image_url
        context["cover_alt_text"] = repository.cover_alt_text
        context["audio_items"] = list(repository.audio_by_id.items())
        if (episode_contributors := getattr(repository, "episode_contributors", None)) is not None:
            context["episode_contributors"] = episode_contributors
        if context["page"].pk is None:
            context["page"].pk = repository.post_id
        return context

    def get_context(self, request: HttpRequest, **kwargs: Any) -> "ContextDict":
        context = super().get_context(request, **kwargs)
        request = cast(HtmxHttpRequest, request)
        context["repository"] = repository = self.get_repository(request, kwargs)
        context["render_detail"] = kwargs.get("render_detail", False)
        context["render_for_feed"] = kwargs.get("render_for_feed", False)
        context["updated_timestamp"] = self.get_updated_timestamp()
        context = self.get_context_from_repository(context, repository)
        context_page = copy(self)
        username = context["owner_username"]
        context_page.owner = user_model(username=username) if username else None
        if context["render_for_feed"]:
            # use absolute urls for feed
            context_page.page_url = context["absolute_page_url"]
        else:
            context_page.page_url = context["page_url"]
        context["page"] = context_page
        context["self"] = context_page
        context.update(self.get_cover_image_context(context, blog=context["blog"]))
        if not context["render_for_feed"]:
            # Social meta tags are part of the page; for feeds this would make a rendition per entry.
            context.update(self.get_social_cover_image_context(request=request, blog=context["blog"]))
        # Enable theme selector on post detail pages
        context["has_selectable_themes"] = True
        context["follow_links"] = get_follow_links(context.get("blog"))
        return context

    @property
    def media_ids_from_db(self) -> TypeToIdSet:
        return {k: set(v) for k, v in self.media_lookup.items()}

    def _media_ids_from_body(self, body: StreamField) -> TypeToIdSet:
        return media_ids_from_body(self, body)

    @property
    def media_ids_from_body(self) -> TypeToIdSet:
        return self._media_ids_from_body(self.body)

    def sync_media_ids(self) -> None:
        """Compatibility adapter for :func:`cast.post_media.synchronize_post_media`."""
        synchronize_post_media(self)

    # helper methods for image rendition syncing
    @staticmethod
    def get_all_images_from_queryset(posts: Iterable["Post"]) -> ImagesWithType:
        for post in posts:
            yield from post.get_all_images()

    @staticmethod
    def get_all_renditions_from_queryset_flat(posts: Iterable["Post"]) -> Iterator[Rendition]:
        for image_type, image in Post.get_all_images_from_queryset(posts):
            yield from image.renditions.all()

    @staticmethod
    def get_all_renditions_from_queryset(posts: Iterable["Post"]) -> dict[int, list[Rendition]]:
        all_renditions = Post.get_all_renditions_from_queryset_flat(posts)
        renditions_for_posts: dict[int, list[Rendition]] = {}
        for rendition in all_renditions:
            renditions_for_posts.setdefault(rendition.image_id, []).append(rendition)
        return renditions_for_posts

    def get_all_images(self) -> ImagesWithType:
        """
        Use it like this:
        posts_queryset = Post.objects.prefetch_related("images", "gallery_images")[:10]
        for post in posts_queryset:
            for image_type, image in post.get_all_images():
                print(image_type, image)
        """
        try:
            for image in self.images.all():
                yield "regular", image
            for image in self.gallery_images.all():
                yield "gallery", image
        except ValueError:
            # will be raised on wagtail preview because page_ptr is not set
            pass

    @property
    def comments(self) -> list[dict[str, int | None | str]]:
        ctype = ContentType.objects.get_for_model(self)
        site_id = getattr(settings, "SITE_ID", None)
        qs = comment_model.objects.filter(
            content_type=ctype,
            object_pk=smart_str(self.pk),
            site__pk=site_id,
        )

        # The is_public and is_removed fields are implementation details of the
        # built-in comment model's spam filtering system, so they might not
        # be present on a custom comment model subclass. If they exist, we
        # should filter on them.
        field_names = [f.name for f in comment_model._meta.fields]
        if "is_public" in field_names:
            qs = qs.filter(is_public=True)
        if getattr(settings, "COMMENTS_HIDE_REMOVED", True) and "is_removed" in field_names:
            qs = qs.filter(is_removed=False)

        result = []
        for comment in qs:
            result.append(
                {
                    "id": comment.id,
                    "parent": comment.parent_id,
                    "user": comment.user_name,
                    "date": comment.submit_date,
                    "comment": comment.comment,
                }
            )
        return result

    @property
    def podlove_players(self) -> list[tuple[str, str]]:
        """
        Get the podlove player data for posts containing audio elements.
        """
        result = []
        for pk, audio in self.media_lookup.get("audio", {}).items():
            element_id = f"#audio_{pk}"
            result.append((element_id, audio.get_podlove_url(self.pk)))
        return result

    @staticmethod
    def get_cover_image_context(context: "ContextDict", blog: Optional["Blog"]) -> dict[str, str]:
        if (
            cover_image_url_from_post := context.get("cover_image_url")
        ) is not None and cover_image_url_from_post != "":
            # if the cover image is set in the context, use it
            return {"cover_image_url": cover_image_url_from_post, "cover_alt_text": context.get("cover_alt_text", "")}
        if blog is not None:
            return blog.get_cover_image_context(for_feed=context.get("render_for_feed", False))

        # no cover image set
        return {"cover_image_url": "", "cover_alt_text": ""}

    def _get_cover_rendition(self, filter_spec: str, blog: Optional["Blog"]) -> AbstractRendition | None:
        """The cover of the post, else that of its blog. A broken one counts as none."""
        cover_image = self.cover_image
        if cover_image is None and blog is not None:
            cover_image = blog.cover_image
        return get_rendition_or_none(cast(Image, cover_image), filter_spec) if cover_image else None

    def get_social_cover_image_context(self, *, request: HttpRequest, blog: Optional["Blog"]) -> dict[str, str | int]:
        rendition = self._get_cover_rendition(SOCIAL_COVER_RENDITION_SPEC, blog)
        if rendition is None:
            return {
                "social_cover_image_url": "",
                "social_cover_image_width": "",
                "social_cover_image_height": "",
            }
        cover_url = rendition.url
        if hasattr(request, "build_absolute_uri"):
            cover_url = request.build_absolute_uri(cover_url)
        return {
            "social_cover_image_url": cover_url,
            "social_cover_image_width": rendition.width,
            "social_cover_image_height": rendition.height,
        }

    def get_cover_image_poster_url(self, *, request: HttpRequest | None, blog: Optional["Blog"]) -> str:
        rendition = self._get_cover_rendition(PODLOVE_POSTER_RENDITION_SPEC, blog)
        if rendition is None:
            return ""
        poster_url = rendition.url
        if request is not None and hasattr(request, "build_absolute_uri"):
            poster_url = request.build_absolute_uri(poster_url)
        return poster_url

    def get_description(
        self,
        *,
        request: HttpRequest,
        render_detail: bool = False,
        render_for_feed: bool = True,
        escape_html: bool = True,
        remove_newlines: bool = True,
        repository: PostDetailContext | None = None,
    ) -> str:
        """Compatibility wrapper for :func:`cast.presenters.render_post_description`."""
        return render_post_description(
            self,
            request=request,
            render_detail=render_detail,
            render_for_feed=render_for_feed,
            escape_html=escape_html,
            remove_newlines=remove_newlines,
            repository=repository,
        )

    def get_absolute_url(self) -> str:
        """This is needed for django-fluentcomments."""
        return self.full_url

    def get_site(self) -> Site | None:
        if hasattr(self, "_repository"):
            return self._repository.site
        return super().get_site()

    def get_repository(self, request: HtmxHttpRequest, kwargs: dict[str, Any]) -> PostDetailContext:
        repository = kwargs.get("repository")
        if repository is not None:
            return repository
        return PostDetailContext.create_from_django_models(request=request, post=self)

    def serve(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> TemplateResponse:
        kwargs.setdefault("render_detail", True)
        kwargs["repository"] = repository = self.get_repository(request, kwargs)
        # set the template_base_dir from the post_data to avoid having self.get_template_base_dir() called
        kwargs["template_base_dir"] = repository.template_base_dir
        return apply_blog_robots_header(super().serve(request, *args, **kwargs), repository.blog)

    def get_preview_context(self, request: HttpRequest, mode_name: str) -> "ContextDict":
        repository = PostDetailContext.create_from_django_models(request=request, post=self, preview=True)
        return self.get_context(request, render_detail=True, is_preview=True, repository=repository)

    def _get_dummy_headers(self, original_request: HttpRequest | None = None) -> dict[str, Any]:
        # Private Wagtail 7/8 hook: keep the middleware cache-isolation regression
        # in the compatibility matrix when upgrading Wagtail.
        headers = super()._get_dummy_headers(original_request)
        # Wagtail runs preview through middleware at the public page URL. Give
        # each render a distinct cache key so a cached live response cannot win.
        headers["QUERY_STRING"] = f"{headers.get('QUERY_STRING', '')}&_cast_preview={uuid.uuid4().hex}".lstrip("&")
        return headers

    def serve_preview(self, request: HttpRequest, mode_name: str, *args: Any, **kwargs: Any) -> HttpResponse:
        if getattr(request, "cast_preview_as_visitor", False):
            request.user = AnonymousUser()
        response = super().serve_preview(request, mode_name)
        if isinstance(response, SimpleTemplateResponse):
            from cast.preview_media import announce_pending_images

            response.add_post_render_callback(announce_pending_images)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def save_revision(self, *args: Any, **kwargs: Any) -> Revision:
        """Save the draft, and let the worker start on the renditions its preview needs."""
        from cast.preview_media import queue_draft_media

        revision = super().save_revision(*args, **kwargs)
        queue_draft_media(self)
        return revision

    def save(self, *args: Any, **kwargs: Any) -> None:
        sync_media = kwargs.pop("sync_media", False)
        create_renditions = kwargs.pop("create_renditions", False)
        save_return = super().save(*args, **kwargs)
        if sync_media or create_renditions:
            prepare_post_media(self, sync_media=sync_media, create_renditions=create_renditions)
        return save_return


class CustomEpisodeForm(PostForm):
    """
    Custom form for Episode to validate the podcast_audio field.

    The reason for this is that the podcast_audio field is not required
    for draft episodes, but it is required for published episodes. So
    we have to check which button was clicked in the admin form.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from .contributors import EpisodeContributor

        instance = kwargs.get("instance")
        parent = kwargs.get("parent_page")
        bound = bool(args and args[0] is not None) or kwargs.get("data") is not None
        if (
            instance is not None
            and instance.pk is None
            and not bound
            and parent is not None
            and not instance.contributor_assignments.all()
        ):
            # Hosts of the most recent episode that has any: a special or an empty
            # draft in between must not leave the new episode without hosts.
            hosts: list[EpisodeContributor] = []
            for previous in Episode.objects.child_of(parent).order_by("-visible_date", "-pk")[:20]:
                previous = previous.get_latest_revision_as_object()
                hosts = [
                    assignment
                    for assignment in previous.contributor_assignments.all()
                    if assignment.role == EpisodeContributor.ROLE_HOST and assignment.contributor.visible
                ]
                if hosts:
                    break
            if hosts:
                instance.contributor_assignments.set(
                    [
                        EpisodeContributor(
                            contributor=assignment.contributor,
                            role=assignment.role,
                            link=assignment.link,
                            sort_order=index,
                        )
                        for index, assignment in enumerate(hosts)
                    ]
                )
        super().__init__(*args, **kwargs)
        if self.parent_page is not None:
            self.instance._blog = cast("Blog", self.parent_page.specific)
        season_field = self.fields.get("season")
        if season_field is None:
            return
        try:
            parent_podcast_id = self.instance.blog.pk
        except (AttributeError, ObjectDoesNotExist, ValueError):
            parent_podcast_id = None
        if parent_podcast_id is not None:
            season_field.queryset = season_field.queryset.filter(podcast_id=parent_podcast_id)

    def save(self, commit: bool = True) -> Any:
        is_new = self.instance.pk is None
        episode = super().save(commit=False)
        if is_new and self.parent_page is not None:
            podcast = self.parent_page.specific
            first_role = "host" if getattr(podcast, "contributor_order", "guests_first") == "hosts_first" else "guest"
            assignments = list(episode.contributor_assignments.all())
            assignments.sort(key=lambda assignment: assignment.role != first_role)
            for position, assignment in enumerate(assignments):
                assignment.sort_order = position
            episode.contributor_assignments.set(assignments)
        if commit:
            episode.save()
            self.save_m2m()
        return episode

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        action_publish_values = self.data.getlist("action-publish") if hasattr(self.data, "getlist") else []
        publish_requested = any(action_publish_values) or bool(self.data.get("action-publish"))
        podcast_audio = cleaned_data.get("podcast_audio")
        podcast_audio_id = getattr(podcast_audio, "pk", podcast_audio)
        violation = episode_audio_violation(podcast_audio_id) if publish_requested else None
        if violation is not None:
            raise PublicationRejected((violation,)).as_form_error()
        if publish_requested and not self.errors:
            violation = self._automatic_numbering_violation(cleaned_data)
            if violation is not None:
                raise PublicationRejected((violation,)).as_form_error()
        return cleaned_data

    def _automatic_numbering_violation(self, cleaned_data: dict[str, Any]) -> PublicationViolation | None:
        """Show exhausted automatic numbering as a field error instead of a failed publish."""
        from cast.podcast_numbering import automatic_numbering_violation

        from .index_pages import Podcast

        podcast = self.parent_page.specific if self.parent_page is not None else None
        if not isinstance(podcast, Podcast):
            return None
        # Evaluate the submitted values; the instance still holds the stored ones here.
        candidate = copy(self.instance)
        if candidate.pk is None:
            # Wagtail saves a new page as a draft before publishing it.
            candidate.live = False
        for field_name in ("episode_number", "episode_type", "go_live_at"):
            if field_name in cleaned_data:
                setattr(candidate, field_name, cleaned_data[field_name])
        return automatic_numbering_violation(candidate, podcast)


class Episode(Post):
    """A podcast episode is just a Post with some additional fields."""

    class EpisodeType(models.TextChoices):
        FULL = "full", _("Full")
        TRAILER = "trailer", _("Trailer")
        BONUS = "bonus", _("Bonus")

    podcast_audio: models.ForeignKey = models.ForeignKey(
        "cast.Audio",
        verbose_name=_("podcast audio"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="episodes",
        help_text=_(
            "The audio file for this episode -if this is not set, the episode will not be included in the feed."
        ),
    )
    keywords: models.CharField = models.CharField(
        _("keywords"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            """A comma-delimited-list of up to 12 words for iTunes
            searches. Perhaps include misspellings of the title."""
        ),
    )
    EXPLICIT_CHOICES = ((1, _("yes")), (2, _("no")), (3, _("clean")))
    explicit: models.PositiveSmallIntegerField = models.PositiveSmallIntegerField(
        _("explicit"),
        choices=EXPLICIT_CHOICES,
        help_text=_("Choose clean to mark the content as clean in podcast feeds."),
        default=1,
    )
    block: models.BooleanField = models.BooleanField(
        _("block"),
        default=False,
        help_text=_(
            "Check to block this episode from iTunes because its "
            "content might cause the entire show to be removed from iTunes."
        ),
    )
    episode_number = models.PositiveIntegerField(
        _("episode number"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_("Optional positive episode number used as podcast publishing metadata."),
    )
    episode_type: models.CharField = models.CharField(
        _("episode type"),
        max_length=16,
        choices=EpisodeType.choices,
        blank=True,
        default="",
        help_text=_("Optional podcast episode type. Leave blank to omit the feed tag; blank is equivalent to full."),
    )
    season: models.ForeignKey = models.ForeignKey(
        "cast.Season",
        verbose_name=_("season"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=_("Optional podcast season. It must belong to this episode's podcast."),
    )
    external_guid: models.CharField = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        db_default="",
        verbose_name=_("External GUID"),
        help_text=_(
            "Only for episodes moved from another podcast host: the exact GUID from the old feed. "
            "Podcast apps download an episode again when its GUID changes. Leave blank for new episodes."
        ),
    )

    parent_page_types = ["cast.Podcast"]

    content_panels = Page.content_panels + [
        VisibleDatePanel("visible_date", help_text=VISIBLE_DATE_HELP_TEXT),
        FieldPanel("podcast_audio"),
        MultiFieldPanel(
            [InlinePanel("contributor_assignments", label=_("Contributor"))],
            heading=_("Contributors"),
            help_text=_(
                "Hosts and guests of this episode. Speaker names in the transcript can only be chosen from this list."
            ),
        ),
        EpisodeFeedStatusPanel(heading=_("Feed check")),
        EpisodeTranscriptStatusPanel(heading=_("Transcript")),
        MultiFieldPanel(
            [
                FieldPanel("episode_type"),
                FieldPanel("episode_number"),
                FieldPanel("season"),
                FieldPanel("external_guid"),
            ],
            heading=_("Podcast publishing metadata"),
            classname="collapsed",
            help_text=_(
                "Podcast clients identify feed items by GUID. Episode numbers, types, and seasons are "
                "publishing metadata only."
            ),
        ),
        MultiFieldPanel(
            [FieldPanel("categories", widget=forms.CheckboxSelectMultiple)],
            heading=_("Categories"),
            classname="collapsed",
        ),
        FieldPanel("tags"),
        MultiFieldPanel(
            [
                FieldPanel("cover_image"),
                FieldPanel("cover_alt_text"),
            ],
            heading=_("Cover Image"),
            classname="collapsed",
            help_text=_("Used on episode pages and social cards. Podcast feeds use the podcast artwork."),
        ),
        FieldPanel("body", help_text=BODY_HELP_TEXT),
        FieldPanel("keywords"),
        FieldPanel("explicit"),
        FieldPanel("block"),
    ]

    objects: PageManager = PageManager()
    aliases_homepage: Any  # FIXME: why is this needed?
    base_form_class = CustomEpisodeForm
    exclude_fields_in_copy = [*Post.exclude_fields_in_copy, "external_guid"]
    # Per-instance repository cache; snapshots/deserializers overwrite this on episode instances.
    _visible_contributor_assignments: list["EpisodeContributor"] | None = None

    def get_template(self, request: HttpRequest, *args: Any, **kwargs: Any) -> str:
        """
        Use get_template() from the parent class, but default to the episode template.
        """
        kwargs.setdefault("local_template_name", "episode.html")
        return super().get_template(request, *args, **kwargs)

    def clean(self) -> None:
        super().clean()
        for violation in (self.season_violation(), self.external_guid_violation()):
            if violation is not None:
                raise PublicationRejected((violation,)).as_form_error()

    @property
    def feed_guid(self) -> str:
        """The GUID taken over from another podcast host, or the UUID of this episode."""
        return self.external_guid or super().feed_guid

    def external_guid_violation(self) -> PublicationViolation | None:
        """Report a GUID that belongs to another episode of the podcast."""
        # An alias mirrors its source page, including the GUID.
        if not self.external_guid or self.alias_of_id is not None:
            return None
        try:
            podcast = self.blog
        except (AttributeError, ObjectDoesNotExist, ValueError):
            return None
        same_guid = models.Q(external_guid=self.external_guid)
        try:
            same_guid |= models.Q(uuid=uuid.UUID(self.external_guid))
        except ValueError:
            pass
        others = Episode.objects.using(podcast._state.db).child_of(podcast).filter(same_guid, alias_of__isnull=True)
        if not others.exclude(pk=self.pk).exists():
            return None
        return PublicationViolation(
            field="external_guid",
            code="duplicate",
            message=str(_("Another episode of this podcast already has this GUID.")),
        )

    def season_violation(self) -> PublicationViolation | None:
        """Report a season of another podcast, for example after the episode was moved."""
        if self.season_id is None:
            return None
        try:
            parent_podcast_id = self.blog.pk
        except (AttributeError, ObjectDoesNotExist, ValueError):
            return None
        if parent_podcast_id is None or self.season.podcast_id == parent_podcast_id:
            return None
        return PublicationViolation(
            field="season",
            code="invalid",
            message=str(_("The selected season must belong to this episode's podcast.")),
        )

    def get_context(self, request: HttpRequest, **kwargs: Any) -> "ContextDict":
        context = super().get_context(request, **kwargs)
        context["episode"] = self
        if "episode_contributors" not in context:
            context["episode_contributors"] = self.visible_contributor_assignments
        repository = context.get("repository")
        podcast = context.get("blog")
        if podcast is None and repository is not None and hasattr(repository, "blog"):
            podcast = repository.blog
        if podcast is None:
            podcast = self.podcast
        cover_image_context = self.get_cover_image_context(context, podcast)
        context.update(cover_image_context)
        include_public_transcript_url = (
            not kwargs.get("is_preview") and not context.get("render_for_feed") and self._has_transcript_page
        )
        if hasattr(request, "build_absolute_uri"):
            blog_slug = podcast.slug if podcast is not None else self.blog.slug
            player_url = reverse("cast:twitter-player", kwargs={"episode_slug": self.slug, "blog_slug": blog_slug})
            player_url = request.build_absolute_uri(player_url)
            context["player_url"] = player_url
            if source := first_source(self.podcast_audio, request):
                context["podcast_audio_url"] = source["src"]
                context["podcast_audio_mime_type"] = source["type"]
            if include_public_transcript_url:
                transcript_url = reverse(
                    "cast:episode-transcript",
                    kwargs={"episode_slug": self.slug, "blog_slug": blog_slug},
                )
                context["episode_transcript_url"] = request.build_absolute_uri(transcript_url)
        elif include_public_transcript_url:
            blog_slug = podcast.slug if podcast is not None else self.blog.slug
            context["episode_transcript_url"] = reverse(
                "cast:episode-transcript",
                kwargs={"episode_slug": self.slug, "blog_slug": blog_slug},
            )
        return context

    @property
    def podcast(self) -> Optional["Podcast"]:
        """
        The get_parent() method returns wagtail parent page, which is not
        necessarily a Blog model, but maybe the root page. If it's a Blog
        it has a .blog attribute containing the model which has all the
        attributes like blog.comments_enabled etc.
        """
        parent = self.get_parent()
        if parent is not None:
            return parent.specific
        return None

    @property
    def visible_contributor_assignments(self) -> list["EpisodeContributor"]:
        assignments = self._visible_contributor_assignments
        if assignments is not None:
            return assignments
        prefetched_assignments = getattr(self, "_prefetched_objects_cache", {}).get("contributor_assignments")
        if prefetched_assignments is not None:
            assignments_iterable = prefetched_assignments
        else:
            try:
                assignments_iterable = self.contributor_assignments.select_related("contributor__avatar", "link").all()
            except ValueError:
                return []
        return [
            assignment
            for assignment in assignments_iterable
            if assignment.contributor_id is not None and assignment.contributor.visible
        ]

    def get_enclosure_url(self, audio_format: str) -> str:
        return getattr(self.podcast_audio, audio_format).url

    def get_enclosure_size(self, audio_format: str) -> int:
        if self.podcast_audio is None:
            return 0
        from .audio import Audio

        return cast(Audio, self.podcast_audio).get_file_size(audio_format)

    def get_transcript_or_none(self, repository: EpisodeFeedContext | None = None) -> Optional["Transcript"]:
        if repository is not None:
            podcast_audio, transcript = repository.podcast_audio, repository.transcript
        else:
            podcast_audio = self.podcast_audio  # type: ignore
            try:
                transcript = podcast_audio.transcript
            except (ObjectDoesNotExist, AttributeError):
                transcript = None
        return transcript

    @property
    def transcript(self) -> Optional["Transcript"]:
        return self.get_transcript_or_none()

    @property
    def has_transcript(self) -> bool:
        return self.transcript is not None

    @property
    def _has_transcript_page(self) -> bool:
        """The transcript page is made from the Podlove file; without it the address answers with 404."""
        return (transcript := self.transcript) is not None and bool(transcript.podlove)

    def get_transcript_url(self) -> str:
        return reverse("cast:episode-transcript", kwargs={"blog_slug": self.blog.slug, "episode_slug": self.slug})

    def get_vtt_transcript_url(self, request: HtmxHttpRequest, repository: EpisodeFeedContext | None) -> str | None:
        if (transcript := self.get_transcript_or_none(repository)) is not None:
            if transcript.vtt:
                relative_url = reverse("cast:webvtt-transcript", kwargs={"pk": transcript.pk})
                relative_url = f"{relative_url}?episode_id={self.pk}"
                return request.build_absolute_uri(relative_url)
        return None

    @property
    def podlove_players(self) -> list[tuple[str, str]]:
        players = super().podlove_players
        podcast_audio = self.podcast_audio
        if podcast_audio is None:
            return players
        from .audio import Audio

        podcast_audio = cast(Audio, podcast_audio)
        if podcast_audio.pk is None:
            return players
        if podcast_audio.pk in self.media_lookup.get("audio", {}):
            return players
        element_id = f"#audio_{podcast_audio.pk}"
        players.append((element_id, podcast_audio.get_podlove_url(self.pk)))
        return players

    def get_podcastindex_transcript_url(self, request: HtmxHttpRequest, repository: EpisodeFeedContext) -> str | None:
        if (transcript := self.get_transcript_or_none(repository)) is not None:
            if transcript.dote:
                relative_url = reverse("cast:podcastindex-transcript-json", kwargs={"pk": transcript.pk})
                relative_url = f"{relative_url}?episode_id={self.pk}"
                return request.build_absolute_uri(relative_url)
        return None

    def get_chapters_url(self, request: HtmxHttpRequest, repository: EpisodeFeedContext | None = None) -> str | None:
        if repository is not None:
            if not repository.chapters:
                return None
            audio_pk = repository.podcast_audio.pk
        else:
            podcast_audio = cast("Audio | None", self.podcast_audio)
            if podcast_audio is None or not podcast_audio.chaptermarks.exists():
                return None
            audio_pk = podcast_audio.pk
        relative_url = reverse("cast:chapters-json", kwargs={"pk": audio_pk})
        relative_url = f"{relative_url}?episode_id={self.pk}"
        return request.build_absolute_uri(relative_url)


class HomePage(Page):
    body = StreamField(homepage_content_blocks(), verbose_name=_("body"), use_json_field=True)
    alias_for_page: models.ForeignKey = models.ForeignKey(
        Page,
        related_name="aliases_homepage",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        verbose_name=_("Redirect to another page"),
        help_text=_("Make this page an alias for another page, redirecting to it with a non permanent redirect."),
    )

    content_panels = Page.content_panels + [
        FieldPanel("alias_for_page"),
        FieldPanel("body"),
    ]

    class Meta:
        verbose_name = _("home page")
        verbose_name_plural = _("home pages")

    def serve(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if self.alias_for_page is not None:
            return redirect(cast(Page, self.alias_for_page).url, permanent=False)
        return super().serve(request, *args, **kwargs)
