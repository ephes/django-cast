"""Choose the theme the styleguide renders with."""

from __future__ import annotations

from dataclasses import dataclass

from django.db import IntegrityError
from django.http import Http404
from django.template import TemplateDoesNotExist
from django.template.loader import get_template

from cast.http_types import HtmxHttpRequest
from cast.models import (
    TemplateBaseDirectory,
    get_template_base_dir_choices,
)

STYLEGUIDE_FALLBACK_THEMES = ("bootstrap5", "bootstrap4", "plain")


@dataclass(frozen=True)
class StyleguideTheme:
    active: str
    requested: str | None
    warning: str | None
    choices: list[dict[str, str]]

    @property
    def active_label(self) -> str:
        for choice in self.choices:
            if choice["slug"] == self.active:
                return choice["name"]
        return self.active  # pragma: no cover

    @property
    def requested_label(self) -> str | None:
        if self.requested is None:
            return None
        for choice in self.choices:
            if choice["slug"] == self.requested:
                return choice["name"]
        return self.requested  # pragma: no cover


def resolve_styleguide_theme(request: HtmxHttpRequest) -> StyleguideTheme:
    choices = [{"slug": slug, "name": name} for slug, name in get_template_base_dir_choices()]
    choice_slugs = {choice["slug"] for choice in choices}

    requested_theme = request.GET.get("theme")
    if requested_theme not in choice_slugs:
        requested_theme = None

    current_theme = requested_theme or _current_site_theme(request, choice_slugs)
    active_theme = current_theme
    warning = None

    if not _styleguide_template_exists(active_theme):
        fallback_theme = _find_fallback_theme(choice_slugs)
        if fallback_theme != active_theme:
            warning = f"Styleguide templates for '{active_theme}' were not found. Showing '{fallback_theme}' instead."
        active_theme = fallback_theme

    return StyleguideTheme(active=active_theme, requested=requested_theme, warning=warning, choices=choices)


def _current_site_theme(request: HtmxHttpRequest, available_themes: set[str]) -> str:
    if hasattr(request, "session"):
        session_theme = request.session.get("template_base_dir")
        if session_theme in available_themes:
            return session_theme
    try:
        theme = TemplateBaseDirectory.for_request(request).name
    except (TemplateBaseDirectory.DoesNotExist, IntegrityError):
        theme = None
    if theme in available_themes:
        return theme
    return _find_fallback_theme(available_themes)


def _styleguide_template_exists(theme_slug: str) -> bool:
    try:
        get_template(f"cast/{theme_slug}/styleguide/index.html")
    except TemplateDoesNotExist:
        return False
    return True


def _find_fallback_theme(available_themes: set[str]) -> str:
    for candidate in STYLEGUIDE_FALLBACK_THEMES:
        if candidate in available_themes and _styleguide_template_exists(candidate):
            return candidate
    for candidate in available_themes:
        if _styleguide_template_exists(candidate):
            return candidate
    raise Http404("No styleguide templates available")  # pragma: no cover


def query_params_without_theme(request: HtmxHttpRequest) -> list[tuple[str, str]]:
    return [(key, str(value)) for key, value in request.GET.items() if key != "theme"]


def default_styleguide_theme() -> str:
    available = {slug for slug, _name in get_template_base_dir_choices()}
    return _find_fallback_theme(available)
