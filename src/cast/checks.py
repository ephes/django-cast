"""Django system checks for django-cast."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from stat import S_ISREG
from typing import Any
from urllib.parse import urlsplit

from django.apps import AppConfig, apps
from django.conf import settings
from django.core.checks import Error, Warning, register
from django.template import TemplateDoesNotExist, TemplateSyntaxError
from django.template.loader import get_template

from cast import appsettings
from cast.apps import CAST_MIDDLEWARE
from cast.appsettings import CAST_SETTING_REGISTRY
from cast.podlove import invalid_podlove_theme_override_paths
from cast.post_body_blocks import validate_post_body_block_setting

# Tests replace this, never ``__file__``: coverage.py reads that to decide whether to measure the module.
CAST_DIR = Path(__file__).resolve().parent  # src/cast/

# Source extensions to consider
SOURCE_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".vue", ".css", ".scss", ".sass"})

CAST_SETTING_TYPES: tuple[tuple[str, type], ...] = tuple(
    (name, cast_setting.check_type)
    for name, cast_setting in CAST_SETTING_REGISTRY.items()
    if cast_setting.check_type is not None
)

VALID_AUDIO_PLAYERS = frozenset({"podlove", "custom"})


def _file_mtime(path: Path) -> float | None:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        # A build or branch switch can remove or replace a path during the scan.
        return None
    return info.st_mtime if S_ISREG(info.st_mode) else None


def _newest_source_mtime(source_dir: Path) -> float | None:
    """Return the mtime of the most recently modified source file, or None."""
    mtimes = (_file_mtime(path) for path in source_dir.rglob("*") if path.suffix in SOURCE_EXTENSIONS)
    return max((mtime for mtime in mtimes if mtime is not None), default=None)


def _find_stale_assets(base_dir: Path) -> list[str]:
    """Check all known source→manifest pairs under base_dir and return warnings."""
    stale: list[str] = []

    # django-cast: javascript/src → src/cast/static/cast/vite/manifest.json
    pairs: list[tuple[Path, Path]] = [
        (base_dir / "javascript" / "src", base_dir / "src" / "cast" / "static" / "cast" / "vite" / "manifest.json"),
    ]

    for source_dir, manifest in pairs:
        if not source_dir.is_dir():
            continue
        manifest_mtime = _file_mtime(manifest)
        if manifest_mtime is None:
            continue
        src_mtime = _newest_source_mtime(source_dir)
        if src_mtime is not None and src_mtime > manifest_mtime:
            stale.append(f"{source_dir} is newer than {manifest.name} — run 'just js-build-vite'")

    return stale


@register("cast")
def check_cast_setting_types(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate basic types for core CAST_* settings."""
    errors: list[Error] = []

    for setting_name, expected_type in CAST_SETTING_TYPES:
        value: Any = getattr(settings, setting_name, None)
        if value is None:
            continue
        if not isinstance(value, expected_type):
            errors.append(
                Error(
                    f"{setting_name} must be of type {expected_type.__name__}.",
                    id="cast.E001",
                )
            )

    return errors


@register("cast")
def check_removed_settings(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Warning]:
    """Name settings that no longer have any effect."""
    if not hasattr(settings, "CAST_REPOSITORY"):
        return []
    return [
        Warning(
            "CAST_REPOSITORY was removed in django-cast 0.2.71 and has no effect.",
            hint="Delete it from your settings. Blog lists and feeds are always built from the Django models.",
            id="cast.W003",
        )
    ]


@register("cast")
def check_podlove_theme_settings(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate the nested mapping types used by the Podlove renderer."""
    return [Error(f"{path} must be a mapping.", id="cast.E013") for path in invalid_podlove_theme_override_paths()]


@register("cast")
def check_cast_audio_player_settings(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate the value of the custom-audio-player setting."""
    errors: list[Error] = []

    # Read through the central accessor so an unset value resolves to the
    # registry default; an explicit ``CAST_AUDIO_PLAYER = None`` still skips
    # validation as before.
    player = appsettings.CAST_AUDIO_PLAYER
    if player is not None and player not in VALID_AUDIO_PLAYERS:
        valid = ", ".join(sorted(VALID_AUDIO_PLAYERS))
        errors.append(
            Error(
                f"CAST_AUDIO_PLAYER must be one of: {valid}.",
                id="cast.E005",
            )
        )

    return errors


@register("cast")
def check_blog_feed_item_limit(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate CAST_BLOG_FEED_ITEM_LIMIT: None (complete archive) or a positive integer."""
    limit = appsettings.CAST_BLOG_FEED_ITEM_LIMIT
    if limit is None or (type(limit) is int and limit >= 1):
        return []
    return [
        Error(
            "CAST_BLOG_FEED_ITEM_LIMIT must be None or a positive integer.",
            hint="Use None to include every post, or e.g. 50 to keep the newest 50 posts in blog feeds.",
            id="cast.E011",
        )
    ]


@register("cast")
def check_post_body_block_setting(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate CAST_POST_BODY_BLOCKS custom block factories."""
    return [
        Error(
            message,
            hint="Use dotted no-argument factories returning (name, wagtail.blocks.Block).",
            id="cast.E004",
        )
        for message in validate_post_body_block_setting()
    ]


@register("cast")
def check_asset_freshness(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Warning]:
    """Warn when Vite assets are stale (DEBUG mode only)."""
    warnings: list[Warning] = []

    if not getattr(settings, "DEBUG", False):
        return warnings

    # Try to find the repo root by looking for pyproject.toml above src/cast/
    repo_root = CAST_DIR.parent.parent  # repo root (above src/)
    if not (repo_root / "pyproject.toml").is_file():
        return warnings  # not a development checkout

    for message in _find_stale_assets(repo_root):
        warnings.append(
            Warning(
                message,
                hint="Rebuild with 'just js-build-vite' or 'just js-build-all'.",
                id="cast.W001",
            )
        )

    return warnings


@register("cast")
def check_cast_comments_ordering(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Ensure cast comments app is loaded before django_comments."""
    installed_apps = list(getattr(settings, "INSTALLED_APPS", []))
    cast_comments_app = "cast.comments.apps.CastCommentsConfig"

    django_comments_index = next(
        (
            index
            for index, app_name in enumerate(installed_apps)
            if app_name == "django_comments" or app_name.startswith("django_comments.")
        ),
        None,
    )
    cast_comments_index = next(
        (index for index, app_name in enumerate(installed_apps) if app_name in {"cast.comments", cast_comments_app}),
        None,
    )
    if django_comments_index is None or cast_comments_index is None or cast_comments_index < django_comments_index:
        return []

    return [
        Error(
            f"'{cast_comments_app}' must appear before 'django_comments' in INSTALLED_APPS.",
            hint=f"Move '{cast_comments_app}' before 'django_comments' in settings.INSTALLED_APPS.",
            id="cast.E002",
        )
    ]


@register("cast")
def check_cast_comments_author_edits_session_backend(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Anonymous comment self-editing requires a server-side session backend.

    The owned-comment-ids list lives in the session; under ``signed_cookies`` it
    would travel in the client cookie (readable, non-revocable). The feature is
    optional, so this is a hard requirement with no opt-out.
    """
    from cast.comments import appsettings as comment_appsettings, author_edits

    if comment_appsettings.ALLOW_AUTHOR_EDITS and author_edits.uses_signed_cookie_sessions():
        return [
            Error(
                "CAST_COMMENTS_ALLOW_AUTHOR_EDITS requires a server-side session backend; "
                "the 'signed_cookies' SESSION_ENGINE is not allowed.",
                hint="Use a server-side SESSION_ENGINE such as 'django.contrib.sessions.backends.db'.",
                id="cast.E006",
            )
        ]
    return []


@register("cast")
def check_cast_comments_author_edits_tunables(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate the numeric comment tunables are non-negative integers.

    These are coerced with ``int()`` at runtime, so a non-integer value would
    otherwise surface as an opaque runtime error, and a negative value would give
    surprising list-slicing/timeout behaviour.
    """
    errors: list[Error] = []
    # ``OWNED_IDS_CAP`` 0 means "no cap", ``AUTHOR_EDIT_WINDOW`` 0 means disabled,
    # and ``EDIT_RATE_LIMIT``/``POST_RATE_LIMIT`` 0 mean "disabled"; the rate
    # windows must be positive.
    for name, minimum in (
        ("CAST_COMMENTS_OWNED_IDS_CAP", 0),
        ("CAST_COMMENTS_AUTHOR_EDIT_WINDOW", 0),
        ("CAST_COMMENTS_EDIT_RATE_LIMIT", 0),
        ("CAST_COMMENTS_EDIT_RATE_WINDOW", 1),
        ("CAST_COMMENTS_POST_RATE_LIMIT", 0),
        ("CAST_COMMENTS_POST_RATE_WINDOW", 1),
    ):
        value = getattr(settings, name, None)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            errors.append(
                Error(
                    f"{name} must be an integer >= {minimum}.",
                    id="cast.E007",
                )
            )
    return errors


@register("cast")
def check_cast_comments_author_edits_requires_sessions(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Anonymous comment self-editing relies on ``request.session``.

    Without the sessions app and middleware the ownership-recording and
    edit/delete paths would raise at runtime, so require both when the feature is
    enabled.
    """
    from cast.comments import appsettings as comment_appsettings

    if not comment_appsettings.ALLOW_AUTHOR_EDITS:
        return []
    errors: list[Error] = []
    # ``apps.is_installed`` resolves the app by name, so it accepts both the
    # plain ``"django.contrib.sessions"`` string and the ``SessionsConfig``
    # AppConfig path in INSTALLED_APPS.
    if not apps.is_installed("django.contrib.sessions"):
        errors.append(
            Error(
                "CAST_COMMENTS_ALLOW_AUTHOR_EDITS requires 'django.contrib.sessions' in INSTALLED_APPS.",
                id="cast.E008",
            )
        )
    middleware = getattr(settings, "MIDDLEWARE", [])
    if not any(str(m).endswith("SessionMiddleware") for m in middleware):
        errors.append(
            Error(
                "CAST_COMMENTS_ALLOW_AUTHOR_EDITS requires a session middleware (e.g. "
                "'django.contrib.sessions.middleware.SessionMiddleware') in MIDDLEWARE.",
                id="cast.E008",
            )
        )
    return errors


@register("cast")
def check_cast_required_middleware(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Ensure middleware required by django-cast is present."""
    configured_middleware = set(getattr(settings, "MIDDLEWARE", []))
    missing_middleware = [middleware for middleware in CAST_MIDDLEWARE if middleware not in configured_middleware]
    if not missing_middleware:
        return []

    missing_middleware_str = ", ".join(missing_middleware)
    return [
        Error(
            f"settings.MIDDLEWARE is missing required django-cast middleware: {missing_middleware_str}.",
            hint="Add all entries from cast.apps.CAST_MIDDLEWARE to settings.MIDDLEWARE.",
            id="cast.E003",
        )
    ]


@register("cast")
def check_publication_policy_installed(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Ensure the guarded Wagtail publication boundary was installed."""
    from cast.publication import publication_policy_installed

    if publication_policy_installed():
        return []
    return [
        Error(
            "The django-cast publication policy hook is not installed, so publication rules are not enforced.",
            hint="Use a supported Wagtail version and inspect startup logs for the publication hook warning.",
            id="cast.E010",
        )
    ]


@register("cast")
def check_voxhelm_transcripts_task_backend(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Require the ``cast_transcripts`` TASKS backend once Voxhelm is configured.

    ``cast.voxhelm_tasks`` resolves that backend at import time, so without it the
    first transcript enqueue fails after the remote job was already submitted.
    Only the Django-settings and environment layers are inspected: reading the
    site-scoped ``Voxhelm settings`` model would need database access, which
    system checks must not require.
    """
    # Imported lazily so ``django.setup()`` (which runs ``CastConfig.ready()``)
    # does not pull in the voxhelm package.
    from cast.voxhelm.settings import voxhelm_configured

    if not voxhelm_configured():
        return []
    if "cast_transcripts" in getattr(settings, "TASKS", {}):
        return []
    return [
        Error(
            'Voxhelm is configured but settings.TASKS has no "cast_transcripts" backend, '
            "so queueing transcript completion will fail.",
            hint=(
                'Add a "cast_transcripts" entry to settings.TASKS as described in the '
                '"Transcript Worker" section of the deployment documentation. This check only '
                "reads Django settings and environment variables, so a site that configures "
                "Voxhelm solely through Wagtail 'Voxhelm settings' needs the backend as well."
            ),
            id="cast.E009",
        )
    ]


@register("cast")
def check_theme_contract(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Warning]:
    """Report missing soft-required templates for configured and discovered themes."""
    from cast.models.theme import get_soft_required_template_names, get_template_base_dir_choices

    messages: list[Warning] = []
    for theme in dict(get_template_base_dir_choices()):
        for name in get_soft_required_template_names():
            template_name = f"cast/{theme}/{name}"
            try:
                get_template(template_name)
            except TemplateDoesNotExist:
                message = f"Theme '{theme}' is missing soft-required template '{template_name}'."
            except (IsADirectoryError, TemplateSyntaxError) as exc:
                message = f"Theme '{theme}' cannot load soft-required template '{template_name}': {exc}"
            else:
                continue
            messages.append(
                Warning(
                    message,
                    hint="Provide a valid template before it becomes strictly required in a future release.",
                    id="cast.W002",
                )
            )
    return messages


@register("cast")
def check_cast_voxhelm_api_base(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Validate the deployment-only CAST_VOXHELM_API_BASE when it is set."""
    from django.core.exceptions import ImproperlyConfigured

    from cast.voxhelm.settings import deployment_api_base, validate_api_base

    value = deployment_api_base()
    if value in {None, ""}:
        return []
    try:
        validate_api_base(value)
    except ImproperlyConfigured as exc:
        return [
            Error(
                str(exc),
                hint="Set CAST_VOXHELM_API_BASE to the Voxhelm service root, e.g. https://voxhelm.example.com.",
                id="cast.E012",
            )
        ]
    return []


@register("cast")
def check_newsletter_task_backend(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Require ``CAST_NEWSLETTER_TASK_BACKEND`` to name a configured Django Tasks backend."""
    alias = appsettings.CAST_NEWSLETTER_TASK_BACKEND
    # Without a TASKS setting, django-tasks provides only the "default" backend.
    if alias in getattr(settings, "TASKS", {"default": {}}):
        return []
    return [
        Error(
            f'CAST_NEWSLETTER_TASK_BACKEND is "{alias}", but settings.TASKS has no backend with that name, '
            "so queueing a newsletter will fail.",
            hint="Add the backend to settings.TASKS or set CAST_NEWSLETTER_TASK_BACKEND to an existing one.",
            id="cast.E014",
        )
    ]


@register("cast")
def check_rendition_task_backend(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error]:
    """Require ``CAST_RENDITION_TASK_BACKEND`` to name a configured Django Tasks backend."""
    alias = appsettings.CAST_RENDITION_TASK_BACKEND
    # A list compares values without hashing, which would fail for a misconfigured list.
    if alias in list(getattr(settings, "TASKS", {"default": {}})):
        return []
    return [
        Error(
            f'CAST_RENDITION_TASK_BACKEND is "{alias}", but settings.TASKS has no backend with that name, '
            "so replaced images will not get new renditions.",
            hint="Add the backend to settings.TASKS or set CAST_RENDITION_TASK_BACKEND to an existing one.",
            id="cast.E015",
        )
    ]


@register("cast")
def check_conversion(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[Error | Warning]:
    """Validate the settings that have images and videos converted by the service."""
    from cast.conversion import look_after_jobs

    messages: list[Error | Warning] = []

    def error(message: str) -> None:
        messages.append(Error(message, id="cast.E016"))

    if appsettings.CAST_VIDEO_ORIGINAL_ACCESS not in ("public", "editors"):
        error('CAST_VIDEO_ORIGINAL_ACCESS must be "public" or "editors".')
    base, key = appsettings.CAST_MEDIAHELM_API_BASE, appsettings.CAST_MEDIAHELM_API_KEY
    if not base and not key:
        if appsettings.CAST_VIDEO_ORIGINAL_ACCESS == "editors":
            messages.append(
                Warning(
                    'CAST_VIDEO_ORIGINAL_ACCESS is "editors", but this site does not convert videos, '
                    "so visitors cannot play any.",
                    hint="Set CAST_MEDIAHELM_API_BASE and CAST_MEDIAHELM_API_KEY.",
                    id="cast.W004",
                )
            )
        return messages
    if not base or not key:
        error("CAST_MEDIAHELM_API_BASE and CAST_MEDIAHELM_API_KEY only work together.")
    if base and not _is_plain_address(base):
        error("CAST_MEDIAHELM_API_BASE must be an http:// or https:// address without user, query or fragment.")
    if key and not (isinstance(key, str) and key.isascii() and key.isprintable() and " " not in key):
        error("CAST_MEDIAHELM_API_KEY contains characters that no key has, for example a line break.")
    for name, lowest, highest in (("CAST_VIDEO_LONG_EDGE", 320, 7680), ("CAST_VIDEO_MAX_FPS", 1, 120)):
        value = getattr(appsettings, name)
        if type(value) is not int or not lowest <= value <= highest:
            error(f"{name} must be a whole number from {lowest} to {highest}.")
        elif name == "CAST_VIDEO_LONG_EDGE" and value % 2:
            error(f"{name} must be an even number.")
    alias = appsettings.CAST_RENDITION_TASK_BACKEND
    is_known = alias in list(getattr(settings, "TASKS", {"default": {}}))  # else cast.E015 reports it
    if is_known and not look_after_jobs.using(backend=alias).get_backend().supports_defer:
        messages.append(
            Error(
                f'CAST_RENDITION_TASK_BACKEND is "{alias}", which cannot run tasks later, '
                "so images and videos are never sent to the conversion service.",
                hint="Name a database backend with a running db_worker.",
                id="cast.E017",
            )
        )
    return messages


def _is_plain_address(address: object) -> bool:
    try:
        parts = urlsplit(str(address))
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        return False
    is_complete = parts.scheme in {"http", "https"} and bool(parts.hostname)
    return is_complete and not any(character in str(address) for character in "@?#\\ \n\r\t")
