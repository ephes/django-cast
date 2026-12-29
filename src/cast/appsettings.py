from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Union

from django.conf import settings
from django.db.models.signals import post_delete
from wagtail.images import get_image_model
from wagtail.images.signal_handlers import post_delete_file_cleanup

_AUDIO_UPLOAD_MAX_BYTES = 512 * 1024 * 1024
_VIDEO_UPLOAD_MAX_BYTES = 2 * 1024 * 1024 * 1024
_EDITOR_MEDIA_PROBE_SECONDS = 10
_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS = 7200
_MEDIA_PROBE_SECONDS = 30
_TRANSCRIPT_UPLOAD_MAX_BYTES = 10 * 1024 * 1024
_CODE_BLOCK_MAX_SOURCE_LENGTH = 32 * 1024
_GALLERY_TOKEN_MAX_AGE_SECONDS = 24 * 60 * 60
# Curated Pygments aliases for code blocks; anything else renders as plain text.
_CODE_BLOCK_LANGUAGES = [
    "bash",
    "c",
    "console",
    "cpp",
    "css",
    "diff",
    "django",
    "docker",
    "go",
    "html",
    "ini",
    "java",
    "javascript",
    "jinja",
    "js",
    "json",
    "kotlin",
    "make",
    "markdown",
    "md",
    "nginx",
    "php",
    "postgresql",
    "pycon",
    "pytb",
    "python",
    "python3",
    "py",
    "rb",
    "ruby",
    "rust",
    "scss",
    "sh",
    "shell",
    "sql",
    "swift",
    "text",
    "toml",
    "ts",
    "typescript",
    "xml",
    "yaml",
    "yml",
]


@dataclass(frozen=True)
class CastSetting:
    default: Any
    check_type: type | None = None


CAST_SETTING_REGISTRY: dict[str, CastSetting] = {
    "CAST_COMMENTS_ENABLED": CastSetting(False, bool),
    "CAST_COMMENTS_ALLOWED_TARGET_MODELS": CastSetting([], list),
    "CAST_COMMENTS_ALLOW_AUTHOR_EDITS": CastSetting(False, bool),
    "CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER": CastSetting(False, bool),
    "CAST_COMMENTS_FORM_CSS_CLASS": CastSetting("comments-form form-horizontal"),
    "CAST_COMMENTS_LABEL_CSS_CLASS": CastSetting("col-sm-2"),
    "CAST_COMMENTS_FIELD_CSS_CLASS": CastSetting("col-sm-10"),
    "CAST_COMMENTS_OWNED_IDS_CAP": CastSetting(200),
    "CAST_COMMENTS_AUTHOR_EDIT_WINDOW": CastSetting(0),
    "CAST_COMMENTS_EDIT_RATE_LIMIT": CastSetting(30),
    "CAST_COMMENTS_EDIT_RATE_WINDOW": CastSetting(60),
    "CAST_COMMENTS_POST_RATE_LIMIT": CastSetting(20),
    "CAST_COMMENTS_POST_RATE_WINDOW": CastSetting(600),
    "CAST_CUSTOM_THEMES": CastSetting([], list),
    "CAST_FOLLOW_LINKS": CastSetting({}, dict),
    "CHOOSER_PAGINATION": CastSetting(10),
    "MENU_ITEM_PAGINATION": CastSetting(20),
    "POST_LIST_PAGINATION": CastSetting(5),
    "DELETE_WAGTAIL_IMAGES": CastSetting(True),
    "CAST_FILTERSET_FACETS": CastSetting(
        ["search", "date", "date_facets", "category_facets", "tag_facets", "o"], list
    ),
    "CAST_IMAGE_FORMATS": CastSetting(["jpeg", "avif"], list),
    "CAST_REGULAR_IMAGE_SLOT_DIMENSIONS": CastSetting([(1110, 740)], list),
    "CAST_GALLERY_IMAGE_SLOT_DIMENSIONS": CastSetting([(1110, 740), (120, 80)], list),
    "CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB": CastSetting(True, bool),
    # Validated by the cast.E015 system check (an alias in settings.TASKS).
    "CAST_RENDITION_TASK_BACKEND": CastSetting("default", str),
    # The dotted path of a class like cast.video_conversion.FFmpegConverter. Empty: videos stay as they are.
    # Validated by the cast.E016 system check, like the other settings of the conversion.
    "CAST_VIDEO_CONVERTER": CastSetting("", str),
    "CAST_VIDEO_LONG_EDGE": CastSetting(1920, int),
    "CAST_VIDEO_MAX_FPS": CastSetting(30, int),
    "CAST_VIDEO_ORIGINAL_ACCESS": CastSetting("public", str),
    "CAST_VIDEO_TASK_BACKEND": CastSetting("default", str),
    "CAST_VIDEO_TIME_LIMIT": CastSetting(4 * 60 * 60, int),
    "CAST_FEED_ITUNES_SUMMARY": CastSetting(True, bool),
    "CAST_FEED_ALL_EPISODES": CastSetting(False, bool),
    "CAST_FEED_BODY_ONLY": CastSetting(False, bool),
    "CAST_FEED_EXPLICIT_TRUE_FALSE": CastSetting(False, bool),
    # Validated by the cast.E011 system check (None or a positive int).
    "CAST_BLOG_FEED_ITEM_LIMIT": CastSetting(None),
    "CAST_PODLOVE_PLAYER_THEMES": CastSetting({}, dict),
    "CAST_AUDIO_PLAYER": CastSetting("podlove", str),
    "CAST_AUDIO_PLAYER_COMPACT_ON_PHONES": CastSetting(False, bool),
    "CAST_EDITOR_SCOPES": CastSetting(
        {
            # django-cast deliberately has a single write bucket (create/update are not split),
            # so the standard IndieAuth post-write scopes ``create``/``update`` both satisfy it.
            # ``media`` (IndieAuth's upload-endpoint scope) and other aliases are intentionally
            # NOT bundled here: a site whose issuer uses them maps them in via this setting.
            "write": {"write", "create", "update"},
            "publish": {"publish"},
            "delete": {"delete"},
        }
    ),
    "CAST_PRIVATE_MEDIA_ROOT": CastSetting(""),
    "CAST_AUDIO_UPLOAD_SINGLE_FILE": CastSetting(False, bool),
    # False: no page "Post photos" and no button for several photos in galleries.
    "CAST_POST_PHOTOS": CastSetting(True, bool),
    "CAST_AUDIO_UPLOAD_MAX_BYTES": CastSetting(_AUDIO_UPLOAD_MAX_BYTES),
    "CAST_VIDEO_UPLOAD_MAX_BYTES": CastSetting(_VIDEO_UPLOAD_MAX_BYTES),
    "CAST_EDITOR_MEDIA_PROBE_SECONDS": CastSetting(_EDITOR_MEDIA_PROBE_SECONDS),
    "CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS": CastSetting(_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS),
    "CAST_MEDIA_UPLOAD_LOCK_DIR": CastSetting("", str),
    "CAST_MEDIA_PROBE_SECONDS": CastSetting(_MEDIA_PROBE_SECONDS),
    # False: the Wagtail admin has no Voxhelm settings, and stored ones do not count.
    "CAST_VOXHELM_SITE_SETTINGS": CastSetting(True, bool),
    "CAST_MEDIA_STALE_MIN_AGE_DAYS": CastSetting(7, int),
    "CAST_TRANSCRIPT_UPLOAD_MAX_BYTES": CastSetting(_TRANSCRIPT_UPLOAD_MAX_BYTES, int),
    "CAST_CODE_BLOCK_MAX_SOURCE_LENGTH": CastSetting(_CODE_BLOCK_MAX_SOURCE_LENGTH, int),
    "CAST_CODE_BLOCK_LANGUAGES": CastSetting(_CODE_BLOCK_LANGUAGES, list),
    "CAST_GALLERY_TOKEN_MAX_AGE": CastSetting(_GALLERY_TOKEN_MAX_AGE_SECONDS, int),
    "CAST_STYLEGUIDE_TRANSCRIPT_EXCERPT_SEGMENTS": CastSetting(2),
    "CAST_STYLEGUIDE_BODY_GALLERY_LIMIT": CastSetting(1),
    "CAST_STYLEGUIDE_GENERATE_RENDITIONS": CastSetting(False),
    "CAST_POST_BODY_BLOCKS": CastSetting(None),
    "CAST_PUBLIC_IMAGES_API": CastSetting(False, bool),
    # An alias in settings.MAILERS (Django 6.1+), else the dotted path of an email backend; None uses the default.
    "CAST_NEWSLETTER_MAILER": CastSetting(None),
    # Validated by the cast.E014 system check (an alias in settings.TASKS).
    "CAST_NEWSLETTER_TASK_BACKEND": CastSetting("default", str),
    "CAST_NEWSLETTER_PENDING_DAYS": CastSetting(7, int),
    "CAST_NEWSLETTER_SIGNUP_RATE_LIMIT": CastSetting(5, int),
    "CAST_NEWSLETTER_SIGNUP_RATE_WINDOW": CastSetting(3600, int),
    # Defaults for settings whose accessor lives in comments/appsettings.py
    # (it layers legacy FLUENT_* fallbacks on top of these).
    "CAST_COMMENTS_EXCLUDE_FIELDS": CastSetting(()),
    "CAST_COMMENTS_DEFAULT_MODERATOR": CastSetting("cast.moderation.Moderator"),
}

_DYNAMIC_SETTING_DEFAULTS: dict[str, Any] = {
    setting_name: cast_setting.default for setting_name, cast_setting in CAST_SETTING_REGISTRY.items()
}


if TYPE_CHECKING:
    CAST_MEDIA_STALE_MIN_AGE_DAYS: int
    CAST_COMMENTS_ENABLED: bool
    CAST_COMMENTS_ALLOWED_TARGET_MODELS: list[str]
    CAST_COMMENTS_ALLOW_AUTHOR_EDITS: bool
    CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER: bool
    CAST_COMMENTS_FORM_CSS_CLASS: str
    CAST_COMMENTS_LABEL_CSS_CLASS: str
    CAST_COMMENTS_FIELD_CSS_CLASS: str
    CAST_COMMENTS_OWNED_IDS_CAP: int
    CAST_COMMENTS_AUTHOR_EDIT_WINDOW: int
    CAST_COMMENTS_EDIT_RATE_LIMIT: int
    CAST_COMMENTS_EDIT_RATE_WINDOW: int
    CAST_COMMENTS_POST_RATE_LIMIT: int
    CAST_COMMENTS_POST_RATE_WINDOW: int
    CAST_CUSTOM_THEMES: list[tuple[str, str]]
    CAST_FOLLOW_LINKS: dict[str, str]
    CHOOSER_PAGINATION: int
    MENU_ITEM_PAGINATION: int
    POST_LIST_PAGINATION: int
    DELETE_WAGTAIL_IMAGES: bool
    CAST_FILTERSET_FACETS: list[str]
    CAST_IMAGE_FORMATS: list[str]
    CAST_REGULAR_IMAGE_SLOT_DIMENSIONS: list[tuple[int, int]]
    CAST_GALLERY_IMAGE_SLOT_DIMENSIONS: list[tuple[int, int]]
    CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB: bool
    CAST_RENDITION_TASK_BACKEND: str
    CAST_VIDEO_CONVERTER: str
    CAST_VIDEO_LONG_EDGE: int
    CAST_VIDEO_MAX_FPS: int
    CAST_VIDEO_ORIGINAL_ACCESS: str
    CAST_VIDEO_TASK_BACKEND: str
    CAST_VIDEO_TIME_LIMIT: int
    CAST_FEED_ITUNES_SUMMARY: bool
    CAST_FEED_ALL_EPISODES: bool
    CAST_FEED_BODY_ONLY: bool
    CAST_FEED_EXPLICIT_TRUE_FALSE: bool
    CAST_BLOG_FEED_ITEM_LIMIT: int | None
    CAST_PODLOVE_PLAYER_THEMES: dict[str, Any]
    CAST_AUDIO_PLAYER: str
    CAST_AUDIO_PLAYER_COMPACT_ON_PHONES: bool
    CAST_EDITOR_SCOPES: dict[str, set[str]]
    CAST_PRIVATE_MEDIA_ROOT: str
    CAST_AUDIO_UPLOAD_SINGLE_FILE: bool
    CAST_POST_PHOTOS: bool
    CAST_AUDIO_UPLOAD_MAX_BYTES: int
    CAST_VIDEO_UPLOAD_MAX_BYTES: int
    CAST_EDITOR_MEDIA_PROBE_SECONDS: int
    CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS: int
    CAST_MEDIA_UPLOAD_LOCK_DIR: str
    CAST_VOXHELM_SITE_SETTINGS: bool
    CAST_MEDIA_PROBE_SECONDS: float
    CAST_TRANSCRIPT_UPLOAD_MAX_BYTES: int
    CAST_CODE_BLOCK_MAX_SOURCE_LENGTH: int
    CAST_CODE_BLOCK_LANGUAGES: list[str]
    CAST_GALLERY_TOKEN_MAX_AGE: int
    CAST_STYLEGUIDE_TRANSCRIPT_EXCERPT_SEGMENTS: int
    CAST_STYLEGUIDE_BODY_GALLERY_LIMIT: int
    CAST_STYLEGUIDE_GENERATE_RENDITIONS: bool
    CAST_POST_BODY_BLOCKS: dict[str, list[str]] | None
    CAST_PUBLIC_IMAGES_API: bool
    CAST_NEWSLETTER_MAILER: str | None
    CAST_NEWSLETTER_TASK_BACKEND: str
    CAST_NEWSLETTER_PENDING_DAYS: int
    CAST_NEWSLETTER_SIGNUP_RATE_LIMIT: int
    CAST_NEWSLETTER_SIGNUP_RATE_WINDOW: int
    CAST_COMMENTS_EXCLUDE_FIELDS: tuple[str, ...]
    CAST_COMMENTS_DEFAULT_MODERATOR: str


def __getattr__(name: str) -> Any:
    if name in CAST_SETTING_REGISTRY:
        value = getattr(settings, name, CAST_SETTING_REGISTRY[name].default)
        if isinstance(value, list | dict):
            return value.copy()
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


SettingValue = Union[str, bool, int]


def set_default_if_not_set(setting_name: str, default_value: SettingValue) -> None:
    if getattr(settings, setting_name, None) is None:
        setattr(settings, setting_name, default_value)


DEFAULT_VALUES: list[tuple[str, SettingValue]] = [
    ("SITE_ID", 1),
    ("WAGTAIL_SITE_NAME", "Cast"),
    ("CRISPY_TEMPLATE_PACK", "bootstrap4"),
    ("CRISPY_ALLOWED_TEMPLATE_PACKS", "bootstrap4"),
]


def init_cast_settings() -> None:
    if not getattr(settings, "DELETE_WAGTAIL_IMAGES", CAST_SETTING_REGISTRY["DELETE_WAGTAIL_IMAGES"].default):
        # Have a way to deactivate wagtails post_delete_file_cleanup
        # which deletes the file physically when developing against S3
        # cast has to be after wagtail in INSTALLED_APPS for this to work
        post_delete.disconnect(post_delete_file_cleanup, sender=get_image_model())

    for setting_name, default_value in DEFAULT_VALUES:
        set_default_if_not_set(setting_name, default_value)
