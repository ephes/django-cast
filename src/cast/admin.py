import logging
from typing import TYPE_CHECKING

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import ModelAdmin
from django.db.models import QuerySet

from .media_derivation import save_audio_with_derivations, save_video_with_derivations
from .media_ingest import AUDIO_FILE_FIELDS, rename_uncommitted_files
from .models import (
    Audio,
    Blog,
    ChapterMark,
    Episode,
    ItunesArtWork,
    Podcast,
    Post,
    Season,
    SpamFilter,
    Video,
)
from .models.index_pages import validate_itunes_categories

if TYPE_CHECKING:
    from django.forms import Form
    from django.http import HttpRequest

logger = logging.getLogger(__name__)


class AdminUserMixin:
    @staticmethod
    def get_changeform_initial_data(request: "HttpRequest") -> dict:
        return {"user": request.user, "author": request.user}


@admin.register(Blog)
class BlogModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("title", "owner")
    fields = ("author", "email", "comments_enabled")


class PodcastAdminForm(forms.ModelForm):
    def clean_itunes_categories(self) -> str:
        value = self.cleaned_data.get("itunes_categories") or ""
        validate_itunes_categories(value)
        return value


@admin.register(Podcast)
class PodcastModelAdmin(AdminUserMixin, ModelAdmin):
    form = PodcastAdminForm
    list_display = ("title", "owner")
    fields = (
        "itunes_artwork",
        "itunes_categories",
        "explicit",
        "itunes_type",
        "keywords",
        "automatic_episode_numbering_enabled",
        "next_episode_number",
    )


@admin.register(Season)
class SeasonModelAdmin(ModelAdmin):
    list_display = ("podcast", "number", "name")
    fields = ("podcast", "number", "name")


@admin.register(Post)
class PostModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("title", "owner", "blog")
    fields = (
        "visible_date",
        "title",
        "slug",
        "seo_title",
        "search_description",
    )


@admin.register(Episode)
class EpisodeModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("title", "owner", "blog")
    fields = (
        "visible_date",
        "title",
        "slug",
        "seo_title",
        "search_description",
        "podcast_audio",
        "keywords",
        "explicit",
        "block",
    )


@admin.register(ItunesArtWork)
class ItunesArtWorkModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("pk", "original")
    fields = ("original",)


@admin.action(description="Cache file sizes")
def cache_file_sizes(_modeladmin: ModelAdmin, _request: "HttpRequest", queryset: QuerySet[Audio]) -> None:
    for audio in queryset:
        try:
            audio.refresh_file_size_cache()
        except Audio.DoesNotExist:
            continue  # deleted after the queryset was read; never re-insert it


@admin.register(Audio)
class AudioAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("user", "title", "subtitle", "m4a", "mp3", "oga", "opus")
    fields = ("user", "title", "subtitle", "m4a", "mp3", "oga", "opus", "data")
    actions = [cache_file_sizes]

    def save_model(self, request: "HttpRequest", obj: Audio, form: "Form", change: bool) -> None:
        if change and set(form.changed_data).intersection(Audio.audio_formats):
            obj.duration = None
        # Without a new name a storage may overwrite the file before, and nobody could tell the two apart.
        rename_uncommitted_files(obj, AUDIO_FILE_FIELDS)
        save_audio_with_derivations(obj)


@admin.register(ChapterMark)
class ChapterMarkModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("start", "title", "link", "image", "audio")


@admin.register(Video)
class VideoModelAdmin(AdminUserMixin, ModelAdmin):
    list_display = ("pk", "user")

    def save_model(self, request: "HttpRequest", obj: Video, form: "Form", change: bool) -> None:
        logger.info(f"poster: {obj.poster}")
        logger.info(f"form: {form.cleaned_data}")
        if change and not form.cleaned_data["poster"]:
            logger.info("poster was cleared")
            obj.calc_poster = False
        save_video_with_derivations(obj)


@admin.action(description="Retrain model from scratch using marked comments")
def retrain(_modeladmin: ModelAdmin, _request: "HttpRequest", queryset: QuerySet[SpamFilter]) -> None:
    for spamfilter in queryset:
        try:
            spamfilter.retrain_from_scratch()
        except ValueError as exc:
            _modeladmin.message_user(_request, str(exc), level=messages.ERROR)


@admin.register(SpamFilter)
class SpamfilterModelAdmin(ModelAdmin):
    readonly_fields = ["spam", "ham"]
    list_display = tuple(["pk", "name"] + readonly_fields)
    fields = ("name", "spam", "ham")
    actions = [retrain]

    @staticmethod
    def spam(obj: SpamFilter) -> dict | str:
        return obj.performance.get("spam", "Not trained / no metrics")

    @staticmethod
    def ham(obj: SpamFilter) -> dict | str:
        return obj.performance.get("ham", "Not trained / no metrics")
