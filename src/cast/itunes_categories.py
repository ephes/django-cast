"""Choosing the podcast categories from Apple's list instead of typing them as JSON."""

import json
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from .models.index_pages import normalized_itunes_categories

# https://podcasters.apple.com/support/1691-apple-podcasts-categories (read in December 2026).
# Feeds carry the names on the left in every language; the texts on the right are what Apple shows.
APPLE_CATEGORIES: dict[str, tuple[Promise, dict[str, Promise]]] = {
    "Arts": (
        pgettext_lazy("podcast category", "Arts"),
        {
            "Books": pgettext_lazy("podcast category", "Books"),
            "Design": pgettext_lazy("podcast category", "Design"),
            "Fashion & Beauty": pgettext_lazy("podcast category", "Fashion & Beauty"),
            "Food": pgettext_lazy("podcast category", "Food"),
            "Performing Arts": pgettext_lazy("podcast category", "Performing Arts"),
            "Visual Arts": pgettext_lazy("podcast category", "Visual Arts"),
        },
    ),
    "Business": (
        pgettext_lazy("podcast category", "Business"),
        {
            "Careers": pgettext_lazy("podcast category", "Careers"),
            "Entrepreneurship": pgettext_lazy("podcast category", "Entrepreneurship"),
            "Investing": pgettext_lazy("podcast category", "Investing"),
            "Management": pgettext_lazy("podcast category", "Management"),
            "Marketing": pgettext_lazy("podcast category", "Marketing"),
            "Non-Profit": pgettext_lazy("podcast category", "Non-Profit"),
        },
    ),
    "Comedy": (
        pgettext_lazy("podcast category", "Comedy"),
        {
            "Comedy Interviews": pgettext_lazy("podcast category", "Comedy Interviews"),
            "Improv": pgettext_lazy("podcast category", "Improv"),
            "Stand-Up": pgettext_lazy("podcast category", "Stand-Up"),
        },
    ),
    "Education": (
        pgettext_lazy("podcast category", "Education"),
        {
            "Courses": pgettext_lazy("podcast category", "Courses"),
            "How To": pgettext_lazy("podcast category", "How To"),
            "Language Learning": pgettext_lazy("podcast category", "Language Learning"),
            "Self-Improvement": pgettext_lazy("podcast category", "Self-Improvement"),
        },
    ),
    "Fiction": (
        pgettext_lazy("podcast category", "Fiction"),
        {
            "Comedy Fiction": pgettext_lazy("podcast category", "Comedy Fiction"),
            "Drama": pgettext_lazy("podcast category", "Drama"),
            "Science Fiction": pgettext_lazy("podcast category", "Science Fiction"),
        },
    ),
    "Government": (pgettext_lazy("podcast category", "Government"), {}),
    "History": (pgettext_lazy("podcast category", "History"), {}),
    "Health & Fitness": (
        pgettext_lazy("podcast category", "Health & Fitness"),
        {
            "Alternative Health": pgettext_lazy("podcast category", "Alternative Health"),
            "Fitness": pgettext_lazy("podcast category", "Fitness"),
            "Medicine": pgettext_lazy("podcast category", "Medicine"),
            "Mental Health": pgettext_lazy("podcast category", "Mental Health"),
            "Nutrition": pgettext_lazy("podcast category", "Nutrition"),
            "Sexuality": pgettext_lazy("podcast category", "Sexuality"),
        },
    ),
    "Kids & Family": (
        pgettext_lazy("podcast category", "Kids & Family"),
        {
            "Education for Kids": pgettext_lazy("podcast category", "Education for Kids"),
            "Parenting": pgettext_lazy("podcast category", "Parenting"),
            "Pets & Animals": pgettext_lazy("podcast category", "Pets & Animals"),
            "Stories for Kids": pgettext_lazy("podcast category", "Stories for Kids"),
        },
    ),
    "Leisure": (
        pgettext_lazy("podcast category", "Leisure"),
        {
            "Animation & Manga": pgettext_lazy("podcast category", "Animation & Manga"),
            "Automotive": pgettext_lazy("podcast category", "Automotive"),
            "Aviation": pgettext_lazy("podcast category", "Aviation"),
            "Crafts": pgettext_lazy("podcast category", "Crafts"),
            "Games": pgettext_lazy("podcast category", "Games"),
            "Hobbies": pgettext_lazy("podcast category", "Hobbies"),
            "Home & Garden": pgettext_lazy("podcast category", "Home & Garden"),
            "Video Games": pgettext_lazy("podcast category", "Video Games"),
        },
    ),
    "Music": (
        pgettext_lazy("podcast category", "Music"),
        {
            "Music Commentary": pgettext_lazy("podcast category", "Music Commentary"),
            "Music History": pgettext_lazy("podcast category", "Music History"),
            "Music Interviews": pgettext_lazy("podcast category", "Music Interviews"),
        },
    ),
    "News": (
        pgettext_lazy("podcast category", "News"),
        {
            "Business News": pgettext_lazy("podcast category", "Business News"),
            "Daily News": pgettext_lazy("podcast category", "Daily News"),
            "Entertainment News": pgettext_lazy("podcast category", "Entertainment News"),
            "News Commentary": pgettext_lazy("podcast category", "News Commentary"),
            "Politics": pgettext_lazy("podcast category", "Politics"),
            "Sports News": pgettext_lazy("podcast category", "Sports News"),
            "Tech News": pgettext_lazy("podcast category", "Tech News"),
        },
    ),
    "Religion & Spirituality": (
        pgettext_lazy("podcast category", "Religion & Spirituality"),
        {
            "Buddhism": pgettext_lazy("podcast category", "Buddhism"),
            "Christianity": pgettext_lazy("podcast category", "Christianity"),
            "Hinduism": pgettext_lazy("podcast category", "Hinduism"),
            "Islam": pgettext_lazy("podcast category", "Islam"),
            "Judaism": pgettext_lazy("podcast category", "Judaism"),
            "Religion": pgettext_lazy("podcast category", "Religion"),
            "Spirituality": pgettext_lazy("podcast category", "Spirituality"),
        },
    ),
    "Science": (
        pgettext_lazy("podcast category", "Science"),
        {
            "Astronomy": pgettext_lazy("podcast category", "Astronomy"),
            "Chemistry": pgettext_lazy("podcast category", "Chemistry"),
            "Earth Sciences": pgettext_lazy("podcast category", "Earth Sciences"),
            "Life Sciences": pgettext_lazy("podcast category", "Life Sciences"),
            "Mathematics": pgettext_lazy("podcast category", "Mathematics"),
            "Natural Sciences": pgettext_lazy("podcast category", "Natural Sciences"),
            "Nature": pgettext_lazy("podcast category", "Nature"),
            "Physics": pgettext_lazy("podcast category", "Physics"),
            "Social Sciences": pgettext_lazy("podcast category", "Social Sciences"),
        },
    ),
    "Society & Culture": (
        pgettext_lazy("podcast category", "Society & Culture"),
        {
            "Documentary": pgettext_lazy("podcast category", "Documentary"),
            "Personal Journals": pgettext_lazy("podcast category", "Personal Journals"),
            "Philosophy": pgettext_lazy("podcast category", "Philosophy"),
            "Places & Travel": pgettext_lazy("podcast category", "Places & Travel"),
            "Relationships": pgettext_lazy("podcast category", "Relationships"),
        },
    ),
    "Sports": (
        pgettext_lazy("podcast category", "Sports"),
        {
            "Baseball": pgettext_lazy("podcast category", "Baseball"),
            "Basketball": pgettext_lazy("podcast category", "Basketball"),
            "Cricket": pgettext_lazy("podcast category", "Cricket"),
            "Fantasy Sports": pgettext_lazy("podcast category", "Fantasy Sports"),
            "Football": pgettext_lazy("podcast category", "American Football"),
            "Golf": pgettext_lazy("podcast category", "Golf"),
            "Hockey": pgettext_lazy("podcast category", "Hockey"),
            "Rugby": pgettext_lazy("podcast category", "Rugby"),
            "Running": pgettext_lazy("podcast category", "Running"),
            "Soccer": pgettext_lazy("podcast category", "Football (Soccer)"),
            "Swimming": pgettext_lazy("podcast category", "Swimming"),
            "Tennis": pgettext_lazy("podcast category", "Tennis"),
            "Volleyball": pgettext_lazy("podcast category", "Volleyball"),
            "Wilderness": pgettext_lazy("podcast category", "Wilderness"),
            "Wrestling": pgettext_lazy("podcast category", "Wrestling"),
        },
    ),
    "Technology": (pgettext_lazy("podcast category", "Technology"), {}),
    "True Crime": (pgettext_lazy("podcast category", "True Crime"), {}),
    "TV & Film": (
        pgettext_lazy("podcast category", "TV & Film"),
        {
            "After Shows": pgettext_lazy("podcast category", "After Shows"),
            "Film History": pgettext_lazy("podcast category", "Film History"),
            "Film Interviews": pgettext_lazy("podcast category", "Film Interviews"),
            "Film Reviews": pgettext_lazy("podcast category", "Film Reviews"),
            "TV Reviews": pgettext_lazy("podcast category", "TV Reviews"),
        },
    ),
}
SELECTS = 2  # Apple shows a podcast in at most two categories


def _options(categories: dict[str, list[str]]) -> list[str]:
    """One value of a select per subcategory, or per category without any: ``["Arts", "Books"]`` as JSON."""
    return [
        json.dumps(path, ensure_ascii=False)
        for category, subcategories in categories.items()
        for path in ([[category, name] for name in subcategories] or [[category]])
    ]


class ItunesCategoriesWidget(forms.Widget):
    """A main and a second category as selects; a podcast that has more keeps them in further ones."""

    template_name = "cast/widgets/itunes_categories.html"

    def id_for_label(self, id_: str) -> str:
        return f"{id_}_0"

    def value_from_datadict(self, data: Any, files: Any, name: str) -> list[str]:
        return data.getlist(name) if hasattr(data, "getlist") else data.get(name, [])

    def get_context(self, name: str, value: list[str] | None, attrs: dict[str, Any] | None) -> dict[str, Any]:
        context = super().get_context(name, None, attrs)
        apple = {}
        for category, (label, subcategories) in APPLE_CATEGORIES.items():
            apple[json.dumps([category])] = str(label)
            for subcategory, sublabel in subcategories.items():
                apple[json.dumps([category, subcategory])] = f"{label} › {sublabel}"
        choices = sorted(apple.items(), key=lambda choice: choice[1].casefold())
        chosen = [option for option in value or [] if option]
        labels = [_("Main category"), _("Second category")]
        context["widget"]["selects"] = [
            {
                "index": index,
                "label": labels[index] if index < SELECTS else _("Further category"),
                "chosen": option,
                "choices": choices,
                "unknown": "" if option in apple else self._label_of_unknown(option),
            }
            for index, option in enumerate(chosen + [""] * (SELECTS - len(chosen)))
        ]
        return context

    @staticmethod
    def _label_of_unknown(option: str) -> str:
        """A category from another list, or from an older one of Apple."""
        try:
            return " › ".join(_path(option)) if option else ""
        except ValidationError:
            return ""


def _path(option: str) -> list[str]:
    try:
        path = json.loads(option)
    except json.JSONDecodeError:
        path = None
    if not isinstance(path, list) or len(path) not in (1, 2) or not all(isinstance(name, str) for name in path):
        raise ValidationError(_("Choose a category from the list."), code="invalid_choice")
    return path


class ItunesCategoriesField(forms.Field):
    """Reads and writes the JSON text of ``Podcast.itunes_categories``."""

    widget = ItunesCategoriesWidget

    def prepare_value(self, value: Any) -> list[str]:
        return value if isinstance(value, list) else _options(normalized_itunes_categories(value or ""))

    def has_changed(self, initial: Any, data: Any) -> bool:
        return self.prepare_value(initial) != [option for option in data or [] if option]

    def to_python(self, value: Any) -> str:
        categories: dict[str, list[str]] = {}
        for option in value or []:
            if option:
                category, *subcategory = _path(option)
                known = categories.setdefault(category, [])
                known.extend(name for name in subcategory if name not in known)
        return json.dumps(categories, ensure_ascii=False) if categories else ""
