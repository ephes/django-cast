"""Wagtail hooks for django-cast admin integration.

Registers custom admin URLs, menu items, and rich-text link handling
for Audio, Video, Transcript, and Contributor media types. Also
registers a Tags snippet viewset for CRUD operations on ``taggit.Tag``
from the Wagtail admin sidebar.
"""

import re
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar, overload
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Model, QuerySet
from django.http import HttpRequest
from django.urls import include, path, re_path, reverse
from django.utils.html import escape, escapejs, format_html, json_script
from django.utils.translation import get_language, gettext_lazy as _
from taggit.models import Tag
from wagtail import hooks
from wagtail.admin.action_menu import ActionMenuItem
from wagtail.admin.menu import MenuItem
from wagtail.admin.panels import FieldPanel
from wagtail.documents.rich_text import DocumentLinkHandler
from wagtail.images import get_image_model
from wagtail.images.models import Image
from wagtail.models import Page
from wagtail.permissions import page_permission_policy
from wagtail.rich_text.pages import PageLinkHandler
from wagtail.snippets.models import register_snippet
from wagtail.snippets.permissions import user_can_access_snippets
from wagtail.snippets.views.snippets import (
    CreateView as SnippetCreateView,
    EditView as SnippetEditView,
    SnippetViewSet,
)

from . import (
    appsettings,
    widgets,  # noqa: F401 -- registers the telepath adapters of blocks and choosers
)
from .admin_urls import audio, contributors, newsletter, photos, transcript, video, voxhelm
from .artwork_chooser import ArtworkChooserViewSet, artwork_chooser_viewset
from .forms import GroupAudioPermissionFormSet, GroupTranscriptPermissionFormSet, GroupVideoPermissionFormSet
from .image_operations import TransformColorspaceToSrgbOperation
from .media_permissions import (
    audio_permission_policy,
    get_image_permission_policy,
    transcript_permission_policy,
    video_permission_policy,
)
from .models import (
    Audio,
    Contributor,
    Episode,
    NewsletterSubscriber,
    Post,
    TranscriptGlossaryTerm,
    get_podcast_transcript_language,
)
from .newsletter.mail import enabled_newsletter_site_for
from .newsletter.sending import blog_for_post
from .transcripts.generation_status import get_transcript_generation_status_context
from .transcripts.glossary import has_common_words
from .views.newsletter_admin import user_can_send_newsletter
from .views.photos import photo_script_options
from .views.voxhelm import VoxhelmSettingsEditView, user_can_generate_transcript_for_episode
from .voxhelm import voxhelm_configured

_T = TypeVar("_T")


@hooks.register("register_log_actions")
def register_publication_log_actions(actions: Any) -> None:
    """Register the History entry used for rejected scheduled publishes."""
    actions.register_action(
        "cast.publish.rejected",
        _("Reject scheduled publication"),
        _("Rejected scheduled publication"),
    )


@hooks.register("register_image_operations")
def register_image_operations() -> list[tuple[str, type[TransformColorspaceToSrgbOperation]]]:
    """Register custom image operations for django-cast renditions."""
    return [("srgb", TransformColorspaceToSrgbOperation)]


@hooks.register("register_admin_urls")
def register_admin_urls() -> list:
    """Register admin URL namespaces for Audio, Video, and Transcript choosers and CRUD views."""
    return [
        path("audio/", include((audio, "castaudio"), namespace="castaudio")),
        path("media/", include((video, "castvideo"), namespace="castvideo")),
        path("contributors/", include((contributors, "cast-contributors"), namespace="cast-contributors")),
        path("transcript/", include((transcript, "cast-transcript"), namespace="cast-transcript")),
        path("voxhelm/", include((voxhelm, "cast-voxhelm"), namespace="cast-voxhelm")),
        path("newsletter/", include((newsletter, "cast-newsletter"), namespace="cast-newsletter")),
        path("photos/", include((photos, "cast-photos"), namespace="cast-photos")),
    ]


@hooks.register("register_admin_urls", order=-1)
def register_voxhelm_settings_edit_url() -> list:
    if not appsettings.CAST_VOXHELM_SITE_SETTINGS:
        return []
    # Match this setting before Wagtail's generic settings route. The stock
    # namespace still supplies the canonical URL for reverse and redirects.
    # Wagtail resolves model names case-insensitively, so match every casing.
    return [
        re_path(
            r"^settings/cast/(?P<model_name>(?i:voxhelmsettings))/(?P<pk>[0-9]+)/$",
            VoxhelmSettingsEditView.as_view(),
            {"app_name": "cast"},
        )
    ]


@hooks.register("register_admin_viewset")
def register_artwork_chooser() -> ArtworkChooserViewSet:
    """The window of ``GuidedPodcastForm``; other forms do not link to it."""
    return artwork_chooser_viewset


@hooks.register("register_permissions")
def register_artwork_permissions() -> QuerySet[Permission]:
    """Uploading a cover needs this one; artwork has no collection."""
    return Permission.objects.filter(content_type__app_label="cast", codename="add_itunesartwork")


@hooks.register("register_group_permission_panel")
def register_audio_permissions_panel() -> type:
    """Offer the audio permissions per collection in the group form."""
    return GroupAudioPermissionFormSet


@hooks.register("register_group_permission_panel")
def register_video_permissions_panel() -> type:
    """Offer the video permissions per collection in the group form."""
    return GroupVideoPermissionFormSet


@hooks.register("register_group_permission_panel")
def register_transcript_permissions_panel() -> type:
    """Offer the transcript permissions per collection in the group form."""
    return GroupTranscriptPermissionFormSet


class PhotosMenuItem(MenuItem):
    """Admin sidebar menu item for posting photos, visible to users who may upload images and add pages."""

    def is_shown(self, request: HttpRequest) -> bool:
        return (
            get_image_model() is Image
            and get_image_permission_policy().user_has_permission(request.user, "add")
            and page_permission_policy.user_has_permission(request.user, "add")
        )


@hooks.register("register_admin_menu_item")
def register_photos_menu_item() -> PhotosMenuItem:
    """Register the page for posting photos right behind the pages."""
    return PhotosMenuItem(
        _("Post photos"),
        reverse("cast-photos:index"),
        name="photos",
        icon_name="image",
        order=110,
    )


@hooks.register("insert_editor_js")
def editor_js_gallery_upload() -> str:
    """Tell the galleries of the page editor how to upload several photos at once."""
    return json_script(photo_script_options(), "cast-gallery-upload") if get_image_model() is Image else ""


class VideoMenuItem(MenuItem):
    """Admin sidebar menu item for Video management, visible to users with video permissions."""

    def is_shown(self, request: HttpRequest) -> bool:
        return video_permission_policy.user_has_any_permission(request.user, ["add", "change", "delete"])


@hooks.register("register_admin_menu_item")
def register_video_menu_item() -> VideoMenuItem:
    """Register the Video menu item in the Wagtail admin sidebar."""
    return VideoMenuItem(
        _("Video"),
        reverse("castvideo:index"),
        name="video",
        icon_name="desktop",
        order=300,
    )


class AudioMenuItem(MenuItem):
    """Admin sidebar menu item for Audio management, visible to users with audio permissions."""

    def is_shown(self, request: HttpRequest) -> bool:
        return audio_permission_policy.user_has_any_permission(request.user, ["add", "change", "delete"])


@hooks.register("register_admin_menu_item")
def register_audio_menu_item() -> AudioMenuItem:
    """Register the Audio menu item in the Wagtail admin sidebar."""
    return AudioMenuItem(
        _("Audio"),
        reverse("castaudio:index"),
        name="audio",
        icon_name="media",
        order=300,
    )


class TranscriptMenuItem(MenuItem):
    """Admin sidebar menu item for Transcript management, visible to users with transcript permissions."""

    def is_shown(self, request: HttpRequest) -> bool:
        return transcript_permission_policy.user_has_any_permission(request.user, ["add", "change", "delete"])


@hooks.register("register_admin_menu_item")
def register_transcript_menu_item() -> TranscriptMenuItem:
    """Register the Transcript menu item in the Wagtail admin sidebar."""
    return TranscriptMenuItem(
        _("Transcript"),
        reverse("cast-transcript:index"),
        name="transcript",
        icon_name="edit",
        order=300,
    )


@hooks.register("insert_editor_js")
def editor_js_audio_and_video_chooser_urls() -> str:
    """
    This hook is used to insert the audio and video chooser urls. This
    simple code stopped working in Wagtail 6.1:
        <script>
            window.chooserUrls = '{0}';
        </script>
    Throwing this error:
        TypeError: Cannot set properties of undefined (setting 'audioChooser')
            at edit/:100:45
    I don't know why, and I don't have time to investigate. So I'm setting
    both urls in one hook and it works again.

    The messages are here because a chooser window that the server refuses to
    open has no response to take them from.
    """
    return format_html(
        """
        <script>
            window.chooserUrls = {{}};
            window.chooserUrls.audioChooser = '{0}';
            window.chooserUrls.videoChooser = '{1}';
            window.castChooserErrors = {{forbidden: '{2}', failed: '{3}'}};
        </script>
        """,
        reverse("castaudio:chooser"),
        reverse("castvideo:chooser"),
        escapejs(
            _(
                "You do not have permission for this. An administrator can allow your group to choose and upload "
                "audio files and videos. If you have been logged out, log in again in another tab."
            )
        ),
        escapejs(_("The server reported an error. Please try again. If it happens again, tell your administrator.")),
    )


class TagsSnippetViewSet(SnippetViewSet):
    """
    This is a snippet viewset for the taggit Tag model. It is used to
    be able to do crud operations on tags from the admin menu.
    """

    panels = [FieldPanel("name")]  # only show the name field
    model = Tag
    icon = "tag"  # change as required
    add_to_admin_menu = True
    menu_label = _("Tags")
    menu_order = 200  # will put in 3rd place (000 being 1st, 100 2nd)
    list_display = ["name", "slug"]
    search_fields = ("name",)


register_snippet(TagsSnippetViewSet)


class GlossaryLanguageWarningMixin:
    """Warn after saving a glossary term whose podcast language has no common-word list."""

    request: HttpRequest

    def form_valid(self, form: Any) -> Any:
        with transaction.atomic():
            # Form validation ran before this lock. Revalidate the cross-term
            # namespace under the same parent-row lock as imports and review.
            Page.objects.filter(pk=form.instance.podcast_id).update(title=F("title"))
            try:
                form.instance.full_clean()
            except ValidationError as exc:
                for field, errors in exc.message_dict.items():
                    form.add_error(field, errors)
                # Wagtail 8's invalid-form response needs this metadata;
                # Wagtail 7 renders the same errors without consulting it.
                self.produced_error_code = "validation_error"
                self.produced_error_message = self.get_error_message()  # type: ignore[attr-defined]
                return self.form_invalid(form)  # type: ignore[attr-defined]
            return super().form_valid(form)  # type: ignore[misc]

    def save_instance(self) -> Model:
        instance = super().save_instance()  # type: ignore[misc]
        assert isinstance(instance, TranscriptGlossaryTerm)
        language = get_podcast_transcript_language(instance.podcast)
        if instance.variant_list and not has_common_words(language):
            messages.warning(
                self.request,
                _(
                    "There is no common-word list for this podcast's transcript language (%(language)s), "
                    "so variants are not replaced automatically; the term still serves as a correct spelling."
                )
                % {"language": language},
            )
        return instance


class TranscriptGlossaryTermCreateView(GlossaryLanguageWarningMixin, SnippetCreateView):
    pass


class TranscriptGlossaryTermEditView(GlossaryLanguageWarningMixin, SnippetEditView):
    pass


class TranscriptGlossaryTermViewSet(SnippetViewSet):
    """Show-wide transcript glossary: correct spellings and misheard variants per podcast."""

    model = TranscriptGlossaryTerm
    icon = "openquote"
    menu_label = _("Transcript glossary")
    add_view_class = TranscriptGlossaryTermCreateView
    edit_view_class = TranscriptGlossaryTermEditView
    list_display = ["term", "podcast", "variant_count"]
    list_filter = ["podcast"]
    search_fields = ["term", "variants"]
    panels = [FieldPanel("podcast"), FieldPanel("term"), FieldPanel("variants"), FieldPanel("notes")]


register_snippet(TranscriptGlossaryTermViewSet)


class ContributorMenuItem(MenuItem):
    """Admin sidebar menu item for Contributor snippets."""

    def is_shown(self, request: HttpRequest) -> bool:
        return user_can_access_snippets(request.user, [Contributor])


@hooks.register("register_admin_menu_item")
def register_contributor_menu_item() -> ContributorMenuItem:
    """Register the Contributor snippet list in the Wagtail admin sidebar."""
    return ContributorMenuItem(
        _("Contributors"),
        reverse("wagtailsnippets_cast_contributor:list"),
        name="contributors",
        icon_name="group",
        order=210,
    )


class GenerateEpisodeTranscriptMenuItem(ActionMenuItem):
    label = _("Generate transcript")
    name = "action-generate-transcript"
    icon_name = "doc-full"
    template_name = "cast/wagtail/voxhelm_generate_transcript_action.html"

    def is_shown(self, context: Mapping[str, Any]) -> bool:
        page = context.get("page")
        if context.get("view") != "edit" or not isinstance(page, Episode):
            return False
        if not voxhelm_configured(request_or_site=context["request"]):
            return False
        return user_can_generate_transcript_for_episode(request=context["request"], episode=page)

    def get_url(self, parent_context: Mapping[str, Any]) -> str:
        page = parent_context["page"]
        return reverse("cast-voxhelm:generate_episode", args=(page.pk,))

    def get_context_data(self, parent_context: Mapping[str, Any]) -> dict[str, Any]:
        context = super().get_context_data(parent_context)
        url = context["url"]
        separator = "&" if "?" in url else "?"
        context["action_url"] = f"{url}{separator}{urlencode({'next': parent_context['request'].get_full_path()})}"
        page = parent_context["page"]
        audio = getattr(page, "podcast_audio", None)
        if isinstance(audio, Audio):
            context["transcript_exists"] = hasattr(audio, "transcript")
            status_context = get_transcript_generation_status_context(audio=audio)
            context["transcript_generation_active"] = status_context["transcript_generation_active"]
        else:
            context["transcript_generation_active"] = False
        return context


@hooks.register("register_page_action_menu_item")
def register_generate_episode_transcript_menu_item() -> GenerateEpisodeTranscriptMenuItem:
    return GenerateEpisodeTranscriptMenuItem(order=70)


class NewsletterSubscriberViewSet(SnippetViewSet):
    """Newsletter subscribers per blog: look up, block or delete addresses."""

    model = NewsletterSubscriber
    icon = "mail"
    # Short enough for the sidebar, which cuts off longer labels.
    menu_label = _("Newsletter")
    add_to_admin_menu = True
    menu_order = 220
    list_display = ["email", "blog", "status", "created", "confirmed_at"]
    list_filter = ["blog", "status"]
    search_fields = ["email"]
    # The proof of consent and the voluntary answer; read-only, and without the secret key.
    inspect_view_enabled = True
    inspect_view_fields = [
        "email",
        "blog",
        "status",
        "created",
        "signup_text",
        "confirmed_at",
        "confirmation_text",
        "signup_reason",
        "blocked_reason",
    ]


register_snippet(NewsletterSubscriberViewSet)


class PostNewsletterMenuItem(ActionMenuItem):
    """Link from a post's editor to its newsletter page (send, test mail, status)."""

    label = _("Newsletter")
    name = "action-newsletter"
    icon_name = "mail"

    def is_shown(self, context: Mapping[str, Any]) -> bool:
        page = context.get("page")
        if context.get("view") != "edit" or not isinstance(page, Post):
            return False
        blog = blog_for_post(page)
        if blog is None or enabled_newsletter_site_for(blog) is None:
            return False
        return user_can_send_newsletter(context["request"], page)

    def get_url(self, parent_context: Mapping[str, Any]) -> str:
        return reverse("cast-newsletter:post", args=(parent_context["page"].pk,))


@hooks.register("register_page_action_menu_item")
def register_post_newsletter_menu_item() -> PostNewsletterMenuItem:
    return PostNewsletterMenuItem(order=75)


_PAGE_LINK = re.compile(r'<a\b[^>]*\blinktype="page"[^>]*>')
_LINK_ID = re.compile(r'\bid="(\d+)"')


def _raw_texts(value: Any) -> Iterator[str]:
    """Yield the strings of stored StreamField data that may contain page links."""
    if isinstance(value, str):
        if 'linktype="page"' in value:
            yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _raw_texts(item)
    elif isinstance(value, Iterable):
        for item in value:
            yield from _raw_texts(item)


def _page_link_ids(html: str) -> Iterator[str]:
    for tag in _PAGE_LINK.findall(html):
        yield from _LINK_ID.findall(tag)


class PageLinkHandlerWithCache(PageLinkHandler):
    """
    This is a custom PageLinkHandler that has a cache to store urls
    for internal pages. This is useful when you have all the pages
    anyway in a repository, and you don't want to hit the database
    while rendering links.

    Inside :meth:`absolute_urls` (feed rendering), links use absolute URLs so
    they still resolve in feed readers; everywhere else they stay relative.
    """

    class _ContextLocalCache(MutableMapping[int, str | None]):
        """Context-local cache storage to avoid leaking URLs between requests."""

        _missing = object()

        def __init__(self, name: str) -> None:
            self._storage: ContextVar[tuple[str | None, dict[int, str | None]] | None] = ContextVar(name, default=None)

        def _get_cache(self) -> dict[int, str | None]:
            state = self._storage.get()
            language = get_language()
            if state is None or state[0] != language:
                state = (language, {})
                self._storage.set(state)
            return state[1]

        def __getitem__(self, key: int) -> str | None:
            return self._get_cache()[key]

        def __setitem__(self, key: int, value: str | None) -> None:
            cache = self._get_cache().copy()
            cache[key] = value
            self._storage.set((get_language(), cache))

        def __delitem__(self, key: int) -> None:
            cache = self._get_cache().copy()
            del cache[key]
            self._storage.set((get_language(), cache))

        def __iter__(self) -> Iterator[int]:
            return iter(self._get_cache())

        def __len__(self) -> int:
            return len(self._get_cache())

        def __contains__(self, key: object) -> bool:
            return key in self._get_cache()

        def clear(self) -> None:
            self._storage.set((get_language(), {}))

        def publish_many(self, entries: Mapping[int, str | None], *, remove: Iterable[int] = ()) -> None:
            """Copy once for a batch so filling a feed's cache stays linear."""
            cache = self._get_cache().copy()
            for key in remove:
                cache.pop(key, None)
            cache.update(entries)
            self._storage.set((get_language(), cache))

        @overload
        def pop(self, key: int) -> str | None: ...  # pragma: no cover

        @overload
        def pop(self, key: int, default: str | None) -> str | None: ...  # pragma: no cover

        @overload
        def pop(self, key: int, default: _T) -> str | None | _T: ...  # pragma: no cover

        def pop(self, key: int, default: object = _missing) -> object:
            cache = self._get_cache().copy()
            value = cache.pop(key) if default is self._missing else cache.pop(key, default)
            self._storage.set((get_language(), cache))
            return value

    cache: _ContextLocalCache = _ContextLocalCache("page_link_handler_cache")
    absolute_cache: _ContextLocalCache = _ContextLocalCache("page_link_handler_absolute_cache")
    _render_absolute_urls: ContextVar[bool] = ContextVar("page_link_handler_absolute_urls", default=False)

    @classmethod
    def cache_url(cls, page_id: int, url: str, absolute_url: str | None = None) -> None:
        cls.cache_urls({page_id: url}, {page_id: absolute_url} if absolute_url is not None else {})

    @classmethod
    def cache_urls(cls, urls: Mapping[int, str], absolute_urls: Mapping[int, str]) -> None:
        """Cache many page URLs with one copy per context-local cache."""
        cls.cache.publish_many(urls)
        cls.absolute_cache.publish_many(
            {page_id: absolute_urls[page_id] for page_id in urls if page_id in absolute_urls},
            remove=(page_id for page_id in urls if page_id not in absolute_urls),
        )

    @classmethod
    def clear_cache(cls) -> None:
        cls.cache.clear()
        cls.absolute_cache.clear()

    @classmethod
    @contextmanager
    def absolute_urls(cls) -> Iterator[None]:
        """Render internal page links with absolute URLs inside this block."""
        token = cls._render_absolute_urls.set(True)
        try:
            yield
        finally:
            cls._render_absolute_urls.reset(token)

    @classmethod
    def prime(cls, posts: Iterable[Any]) -> None:
        """Resolve the internal links of all bodies with one lookup instead of one per paragraph."""
        ids = {int(pk) for post in posts for text in _raw_texts(post.body.raw_data) for pk in _page_link_ids(text)}
        missing = [pk for pk in ids if pk not in cls.cache or pk not in cls.absolute_cache]
        if missing:
            cls.expand_db_attributes_many([{"id": pk} for pk in missing])

    @classmethod
    def expand_db_attributes(cls, attrs: dict[str, Any]) -> str:
        return cls.expand_db_attributes_many([attrs])[0]

    @classmethod
    def expand_db_attributes_many(cls, attrs_list: list[dict[str, Any]]) -> list[str]:
        """Required for Wagtail >= 6.1"""
        absolute = cls._render_absolute_urls.get()
        cache = cls.absolute_cache if absolute else cls.cache
        missing_attrs = [attrs for attrs in attrs_list if int(attrs["id"]) not in cache]
        if missing_attrs:
            relative_urls: dict[int, str | None] = {}
            absolute_urls: dict[int, str | None] = {}
            for attrs, page in zip(missing_attrs, cls.get_many(missing_attrs), strict=True):
                page_id = int(attrs["id"])
                if page is None:
                    relative_urls[page_id] = absolute_urls[page_id] = None
                else:
                    localized = page.localized
                    relative_url = localized.url
                    relative_urls[page_id] = str(relative_url)
                    absolute_urls[page_id] = str(localized.full_url or relative_url)
            cls.cache.publish_many({k: v for k, v in relative_urls.items() if k not in cls.cache})
            cls.absolute_cache.publish_many({k: v for k, v in absolute_urls.items() if k not in cls.absolute_cache})
        return [
            "<a>" if (url := cache[int(attrs["id"])]) is None else f'<a href="{escape(url)}">' for attrs in attrs_list
        ]


class DocumentLinkHandlerWithCache(DocumentLinkHandler):
    """Link to documents like Wagtail, but inside :meth:`looked_up_once` query each document only once.

    A feed renders the paragraphs of all its episodes one by one, often with the same document in each.
    """

    _tags: ContextVar[dict[Any, str] | None] = ContextVar("document_link_tags", default=None)

    @classmethod
    @contextmanager
    def looked_up_once(cls) -> Iterator[None]:
        token = cls._tags.set({})
        try:
            yield
        finally:
            cls._tags.reset(token)

    @classmethod
    def expand_db_attributes_many(cls, attrs_list: list[dict[str, Any]]) -> list[str]:
        tags = cls._tags.get()
        if tags is None:
            return super().expand_db_attributes_many(attrs_list)
        missing = [attrs for attrs in attrs_list if attrs.get("id") not in tags]
        if missing:
            found = super().expand_db_attributes_many(missing)
            tags.update(zip((attrs.get("id") for attrs in missing), found, strict=True))
        return [tags[attrs.get("id")] for attrs in attrs_list]


# Wagtail's own ``register_rich_text_features`` hook registers the default
# ``PageLinkHandler`` with the default order 0. Hooks with the same order run in
# registration order, which depends on when ``cast.wagtail_hooks`` is first
# imported relative to Wagtail's lazy hook search. A higher order makes the
# override independent of import order.
PAGE_LINK_HOOK_ORDER = 1


@hooks.register("register_rich_text_features", order=PAGE_LINK_HOOK_ORDER)
def register_page_link(features: Any) -> None:
    """Replace Wagtail's default page and document link handlers with the cache-aware variants."""
    features.register_link_type(PageLinkHandlerWithCache)
    # Neither replace the handler of a site nor add one without ``wagtail.documents``.
    if features.link_types.get("document") is DocumentLinkHandler:
        features.register_link_type(DocumentLinkHandlerWithCache)
