import json
import logging
import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from wagtail.admin.forms import WagtailAdminPageForm
from wagtail.admin.panels import FieldPanel, MultiFieldPanel
from wagtail.api import APIField
from wagtail.fields import RichTextField
from wagtail.images.models import Image
from wagtail.models import Page, PageManager

from cast import appsettings
from cast.blog_index import (
    apply_repository_context,
    cover_image_context,
    create_blog_filterset,
    create_theme_form,
    next_and_previous_pages,
    other_get_params,
    pagination_context,
    present_blog_index_context,
    public_posts,
    published_posts_for_index,
    unfiltered_published_posts,
)
from cast.http_types import HtmxHttpRequest
from cast.models.itunes import ItunesArtWork
from cast.robots import apply_blog_robots_header

from .pages import Post
from .repository import BlogIndexContext
from .theme import get_template_base_dir, get_template_base_dir_choices

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.core.paginator import Page as DjangoPage
    from django.forms import Form

    from cast.blog_index import PostFilterset


ContextDict = dict[str, Any]

PAGING_FRAGMENT = "_list_of_posts_and_paging_controls.html"


class Season(models.Model):
    """Reusable podcast season metadata scoped to one podcast."""

    podcast: models.ForeignKey = models.ForeignKey(
        "cast.Podcast",
        on_delete=models.CASCADE,
        related_name="seasons",
        help_text=_("Podcast this season belongs to."),
    )
    number: models.PositiveIntegerField = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text=_("Positive season number used in podcast feeds."),
    )
    name: models.CharField = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text=_("Optional season name for Podcasting 2.0 feeds."),
    )

    class Meta:
        ordering = ["podcast_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["podcast", "number"], name="unique_podcast_season_number"),
        ]

    def __str__(self) -> str:
        podcast_title = self.podcast.title if self.podcast_id is not None else _("Podcast")
        label = _("Season %(number)s") % {"number": self.number}
        if self.name:
            return f"{podcast_title}: {label} - {self.name}"
        return f"{podcast_title}: {label}"


class Blog(Page):
    """
    This is the index page for a blog. It contains a list of posts.
    """

    author = models.CharField(
        _("author"),
        max_length=255,
        default=None,
        null=True,
        blank=True,
        help_text=_("Freeform text that will be used in the feed."),
    )
    uuid: models.UUIDField = models.UUIDField(default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email"), null=True, default=None, blank=True)
    comments_enabled: models.BooleanField = models.BooleanField(
        _("comments_enabled"),
        default=True,
        help_text=_("Whether comments are enabled for this blog."),
    )
    cover_image: models.ForeignKey = models.ForeignKey(
        Image,
        verbose_name=_("cover image"),
        help_text=_("An optional cover image."),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    cover_alt_text: models.CharField = models.CharField(_("cover alt text"), max_length=255, blank=True, default="")
    noindex: models.BooleanField = models.BooleanField(
        "noindex",
        default=False,
        help_text=_(
            "Exclude this page and all its subpages from search engines. Their HTML pages are sent with an "
            "X-Robots-Tag header; themes may also add a robots meta tag."
        ),
    )
    # callable choices defer evaluation until the app registry is ready (see theme.py)
    template_base_dir = models.CharField(
        _("template base dir"),
        choices=get_template_base_dir_choices,
        max_length=128,
        default=None,
        null=True,
        blank=True,
        help_text=_(
            "The theme to use for this blog implemented as a template base directory. "
            "If not set, the template base directory will be determined by a site setting."
        ),
    )

    # wagtail
    subtitle: models.CharField = models.CharField(
        verbose_name=_("subtitle"),
        max_length=255,
        default="",
        blank=True,
        help_text=_("The page subtitle as you'd like it to be seen by the public"),
    )
    description = RichTextField(_("description"), blank=True)
    content_panels = Page.content_panels + [
        FieldPanel("subtitle", classname="collapsed"),
        FieldPanel("description", classname="full"),
        FieldPanel("email"),
        FieldPanel("author"),
        FieldPanel("comments_enabled"),
        FieldPanel("template_base_dir"),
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
    ]
    promote_panels = Page.promote_panels + [
        FieldPanel("noindex"),
    ]
    api_fields = [
        APIField("description"),
    ]

    subpage_types = ["cast.Post"]
    is_podcast = False

    def __str__(self) -> str:
        return self.title

    def get_template_base_dir(self, request: HtmxHttpRequest) -> str:
        return get_template_base_dir(request, self.template_base_dir)

    def get_template(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> str:
        template_base_dir = kwargs.get("template_base_dir", None)
        if template_base_dir is None:
            template_base_dir = self.get_template_base_dir(request)
        template_name = "blog_list_of_posts.html"  # full template
        if request.htmx:
            target_to_template_name = {
                "paging-area": PAGING_FRAGMENT,
            }
            if request.htmx.target is not None:
                template_name = target_to_template_name.get(request.htmx.target, template_name)
            else:
                logger.warning("HTMX target is None")
        template = f"cast/{template_base_dir}/{template_name}"
        return template

    @property
    def last_build_date(self) -> datetime:
        cached = getattr(self, "_last_build_date", None)
        if cached is not None:
            return cached
        newest_post = unfiltered_published_posts(self).first()
        if newest_post is not None:
            return newest_post.visible_date
        if self.first_published_at is not None:
            return self.first_published_at
        return timezone.now()

    def get_sitemap_urls(self, request: HttpRequest | None = None) -> list[dict[str, Any]]:
        """Report the newest published post as the blog list's ``lastmod``.

        The list changes whenever a post below it is published, but the blog
        page itself is rarely republished.
        """
        urls = super().get_sitemap_urls(request)
        newest_post_published_at = (
            public_posts(Post.objects.using(self._state.db).live())
            .descendant_of(self)
            .aggregate(newest=models.Max("last_published_at"))["newest"]
        )
        if newest_post_published_at is not None:
            for url in urls:
                if url["lastmod"] is None or url["lastmod"] < newest_post_published_at:
                    url["lastmod"] = newest_post_published_at
        return urls

    @property
    def author_name(self) -> str:
        if self.author is not None:
            return self.author
        return ""

    @property
    def unfiltered_published_posts(self) -> models.QuerySet[Post]:
        return unfiltered_published_posts(self)

    def get_filterset(self, get_params: QueryDict) -> "PostFilterset":
        return create_blog_filterset(self, get_params)

    @staticmethod
    def get_published_posts(filtered_posts: models.QuerySet) -> models.QuerySet[Post]:
        return published_posts_for_index(filtered_posts)

    @staticmethod
    def get_next_and_previous_pages(page: "DjangoPage") -> dict[str, int | None | bool]:
        return next_and_previous_pages(page)

    def get_pagination_context(self, posts_queryset: models.QuerySet["Post"], get_params: QueryDict) -> ContextDict:
        return pagination_context(posts_queryset, get_params)

    @staticmethod
    def get_other_get_params(get_params: QueryDict) -> str:
        return other_get_params(get_params)

    @property
    def wagtail_api_pages_url(self) -> str:
        return reverse("cast:api:wagtail:pages:listing")

    @property
    def facet_counts_api_url(self) -> str:
        return reverse("cast:api:facet-counts-detail", kwargs={"pk": self.pk})

    @property
    def search_suggestions_api_url(self) -> str:
        return reverse("cast:api:search-suggestions-detail", kwargs={"pk": self.pk})

    @property
    def theme_list_api_url(self) -> str:
        return reverse("cast:api:theme-list")

    @property
    def theme_update_api_url(self) -> str:
        return reverse("cast:api:theme-update")

    @property
    def podlove_player_config_url(self) -> str:
        return reverse("cast:api:player_config")

    @property
    def comment_post_url(self) -> str:
        ajax_post_url = reverse("comments-post-comment-ajax")
        return ajax_post_url

    @property
    def pagination_page_size(self) -> int:
        return appsettings.POST_LIST_PAGINATION

    def get_theme_form(self, next_path: str, template_base_dir: str) -> "Form":
        return create_theme_form(next_path, template_base_dir)

    def get_cover_image_context(self, *, for_feed: bool = False) -> dict[str, str]:
        return cover_image_context(self, for_feed=for_feed)

    @staticmethod
    def get_context_from_repository(context: ContextDict, repository: BlogIndexContext) -> ContextDict:
        return apply_repository_context(context, repository)

    def get_context(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> ContextDict:
        context = super().get_context(request, *args, **kwargs)
        repository = self.get_repository(request, kwargs)
        return present_blog_index_context(blog=self, request=request, context=context, repository=repository)

    def get_repository(self, request: HtmxHttpRequest, kwargs: dict[str, Any]) -> BlogIndexContext:
        if "repository" in kwargs:
            return kwargs["repository"]
        return BlogIndexContext.create_from_django_models(request=request, blog=self)

    def _theme_lacks_paging_fragment(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> bool:
        """Whether htmx asks for the paging fragment of a theme that has none.

        A tab opened before the visitor switched to a single-page theme still
        pages with htmx.
        """
        if not request.htmx:
            return False
        template_name = self.get_template(request, *args, **kwargs)
        if not template_name.endswith(f"/{PAGING_FRAGMENT}"):
            return False
        try:
            get_template(template_name)
        except TemplateDoesNotExist:
            return True
        return False

    def serve(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        kwargs["repository"] = repository = self.get_repository(request, kwargs)
        kwargs["template_base_dir"] = repository.template_base_dir
        response: HttpResponse
        if self._theme_lacks_paging_fragment(request, *args, **kwargs):
            # Open the requested list page in full, as the link does without htmx.
            response = HttpResponse(headers={"HX-Redirect": request.get_full_path()})
        else:
            response = super().serve(request, *args, **kwargs)
        # One address answers htmx with the list fragment and everyone else with
        # the page: a browser must not show the cached fragment as the page.
        patch_vary_headers(response, ("HX-Request", "HX-Target"))
        return apply_blog_robots_header(response, self)


INVALID_XML_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _valid_category_label(label: object) -> bool:
    return isinstance(label, str) and bool(label.strip()) and INVALID_XML_TEXT.search(label) is None


def _normalize_itunes_categories(categories: dict[str, Any]) -> dict[str, list[str]]:
    return {
        category: [label for label in subcategories if _valid_category_label(label)]
        for category, subcategories in categories.items()
        if _valid_category_label(category) and isinstance(subcategories, list)
    }


def _parse_itunes_categories(value: str) -> dict[str, Any] | None:
    if not value:
        return {}
    try:
        categories = json.loads(value)
    except json.JSONDecodeError:
        return None
    return categories if isinstance(categories, dict) else None


def normalized_itunes_categories(value: str) -> dict[str, list[str]]:
    """The categories a feed publishes for the stored text."""
    return _normalize_itunes_categories(_parse_itunes_categories(value) or {})


def validate_itunes_categories(value: str) -> None:
    """Reject category text that is not a JSON mapping of names to name lists."""
    categories = _parse_itunes_categories(value)
    if categories is None or categories != _normalize_itunes_categories(categories):
        raise ValidationError(
            _("Enter a JSON object mapping category names to lists of subcategory names."),
            code="invalid_itunes_categories",
        )


class PodcastForm(WagtailAdminPageForm):
    """Wagtail page form that validates the iTunes category mapping on every submit.

    A podcast that stores a legacy value must have its categories corrected
    before the editor saves it again. The check lives in editor forms rather
    than ``Podcast.clean()``: Wagtail runs ``full_clean()`` on every page save,
    so a model-level check would make internal saves (for example automatic
    episode numbering) fail for such podcasts. Feeds normalize legacy data.
    """

    itunes_artwork_help_text = _("The image that will be used in the podcast feed as the iTunes artwork.")
    help_texts = {
        "description": _(
            "What your podcast is about, in a few sentences. Podcast apps show this text, and Apple Podcasts "
            "requires it."
        ),
        "email": _(
            "Everybody can read this address in the feed and on the website. Spotify sends the code to it that "
            "confirms the podcast is yours, so use a mailbox that you read."
        ),
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name, help_text in self.help_texts.items():
            if name in self.fields:
                self.fields[name].help_text = help_text
        if "itunes_artwork" in self.fields:  # not on the panel, whose text would win over that of another form
            self.fields["itunes_artwork"].help_text = self.itunes_artwork_help_text

    def clean_itunes_categories(self) -> str:
        value = self.cleaned_data.get("itunes_categories") or ""
        validate_itunes_categories(value)
        return value


class Podcast(Blog):
    """A podcast is a blog with some extra fields for podcasting."""

    class ItunesType(models.TextChoices):
        EPISODIC = "episodic", _("Episodic")
        SERIAL = "serial", _("Serial")

    # atm it's only used for podcast image
    itunes_artwork: models.ForeignKey = models.ForeignKey(
        ItunesArtWork,
        verbose_name=_("itunes artwork"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="podcasts",
    )
    itunes_categories: models.CharField = models.CharField(
        _("itunes_categories"),
        max_length=512,
        blank=True,
        default="",
        help_text=_(
            "A json dict of itunes categories pointing to lists "
            "of subcategories. Taken from this list "
            "https://validator.w3.org/feed/docs/error/InvalidItunesCategory.html"
        ),
    )
    keywords: models.CharField = models.CharField(
        _("keywords"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            """A comma-delimited list of up to 12 words for iTunes
            searches. Perhaps include misspellings of the title."""
        ),
    )
    EXPLICIT_CHOICES = ((1, _("yes")), (2, _("no")), (3, _("clean")))
    explicit: models.PositiveSmallIntegerField = models.PositiveSmallIntegerField(
        _("explicit"),
        default=1,
        choices=EXPLICIT_CHOICES,
        help_text=_("Choose clean to mark the content as clean in podcast feeds."),
    )
    itunes_type: models.CharField = models.CharField(
        _("iTunes type"),
        max_length=16,
        choices=ItunesType.choices,
        blank=True,
        default="",
        help_text=_("Optional Apple Podcasts channel ordering type. Leave blank to omit the feed tag."),
    )
    automatic_episode_numbering_enabled: models.BooleanField = models.BooleanField(
        _("automatic episode numbering enabled"),
        default=False,
        help_text=_("Assign the next podcast-scoped number to blank full episodes on their first publish."),
    )
    contributor_order = models.CharField(
        _("contributor order"),
        max_length=16,
        default="guests_first",
        choices=(("guests_first", _("Guests, then hosts")), ("hosts_first", _("Hosts, then guests"))),
        help_text=_("Default contributor order for new episodes. Existing episode credits keep their order."),
    )
    next_episode_number: models.PositiveIntegerField = models.PositiveIntegerField(
        _("next episode number"),
        default=1,
        validators=[MinValueValidator(1)],
        help_text=_("Next number to try when automatic episode numbering is enabled."),
    )

    content_panels = Page.content_panels + [
        FieldPanel("subtitle", classname="collapsed"),
        FieldPanel("description", classname="full"),
        FieldPanel("email"),
        FieldPanel("author"),
        FieldPanel("comments_enabled"),
        FieldPanel("itunes_artwork"),
        FieldPanel("template_base_dir"),
        MultiFieldPanel(
            [
                FieldPanel("itunes_categories"),
                FieldPanel("keywords"),
                FieldPanel("explicit"),
                FieldPanel("itunes_type"),
                FieldPanel("contributor_order"),
                FieldPanel("automatic_episode_numbering_enabled"),
                FieldPanel("next_episode_number"),
            ],
            heading=_("Podcast Settings"),
            classname="collapsed",
        ),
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
    ]

    promote_panels = Page.promote_panels + [
        FieldPanel("noindex"),
    ]

    subpage_types = ["cast.Post", "cast.Episode"]
    is_podcast = True

    objects: PageManager = PageManager()
    aliases_homepage: Any  # don't know why this is needed FIXME

    base_form_class = PodcastForm

    @property
    def itunes_categories_parsed(self) -> dict[str, list[str]]:
        return normalized_itunes_categories(self.itunes_categories)

    def get_context(self, request: HtmxHttpRequest, *args: Any, **kwargs: Any) -> ContextDict:
        context = super().get_context(request, *args, **kwargs)
        context["podcast"] = self  # convenience
        return context
