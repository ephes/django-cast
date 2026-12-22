from __future__ import annotations

from typing import Any

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from cast.http_types import HtmxHttpRequest
from cast.styleguide import preview, themes

# Moved names keep their former import path.
from cast.styleguide.preview import (
    StyleguideData as StyleguideData,
    StyleguideRemoteFile as StyleguideRemoteFile,
    StyleguideRemoteVideo as StyleguideRemoteVideo,
)
from cast.styleguide.remote_media import (
    STYLEGUIDE_REMOTE_BYTE_LIMITS as STYLEGUIDE_REMOTE_BYTE_LIMITS,
    STYLEGUIDE_USER_AGENT as STYLEGUIDE_USER_AGENT,
    StyleguideRemoteMedia as StyleguideRemoteMedia,
)
from cast.styleguide.seed import (
    STYLEGUIDE_BLOG_SLUG as STYLEGUIDE_BLOG_SLUG,
    STYLEGUIDE_EPISODE_SLUG as STYLEGUIDE_EPISODE_SLUG,
    STYLEGUIDE_PODCAST_SLUG as STYLEGUIDE_PODCAST_SLUG,
    STYLEGUIDE_POST_SLUG_PREFIX as STYLEGUIDE_POST_SLUG_PREFIX,
    STYLEGUIDE_USER_NAME as STYLEGUIDE_USER_NAME,
    StyleguideAssets as StyleguideAssets,
    StyleguideMedia as StyleguideMedia,
    StyleguideSeedData as StyleguideSeedData,
)
from cast.styleguide.themes import (
    STYLEGUIDE_FALLBACK_THEMES as STYLEGUIDE_FALLBACK_THEMES,
    StyleguideTheme as StyleguideTheme,
)


@transaction.non_atomic_requests
def styleguide(request: HtmxHttpRequest) -> HttpResponse:
    if not _styleguide_is_enabled():
        raise Http404("Styleguide disabled")
    # Rendering seeds pages and media (new rows and files on every request), so
    # even with dev tools enabled only staff may trigger it.
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return redirect_to_login(request.get_full_path(), login_url=reverse("wagtailadmin_login"))
    if not (user.is_active and user.is_staff):
        raise PermissionDenied("The styleguide is limited to staff users.")

    theme = themes.resolve_styleguide_theme(request)
    styleguide_data = preview.build_styleguide_data(request)

    styleguide_sections_template = f"cast/{theme.active}/styleguide/sections.html"
    context: dict[str, Any] = {
        "template_base_dir": theme.active,
        "styleguide_theme_choices": theme.choices,
        "styleguide_active_theme": theme.active,
        "styleguide_active_theme_label": theme.active_label,
        "styleguide_requested_theme": theme.requested,
        "styleguide_requested_theme_label": theme.requested_label,
        "styleguide_warning": theme.warning,
        "styleguide_sections_template": styleguide_sections_template,
        "styleguide_query_params": themes.query_params_without_theme(request),
    }
    context.update(preview.styleguide_context(styleguide_data, request, theme.active))
    if theme.active == "vue":
        context["styleguide_vue_payload"] = preview.styleguide_vue_payload(request, theme, context)

    request.cast_site_template_base_dir = theme.active
    return render(request, f"cast/{theme.active}/styleguide/index.html", context)


def _styleguide_is_enabled() -> bool:
    from cast.dev_tools import dev_tools_enabled

    return dev_tools_enabled()
