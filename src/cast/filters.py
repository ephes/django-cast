import re
from collections.abc import Iterable, Mapping
from datetime import MAXYEAR, MINYEAR, datetime
from typing import Any, Literal, cast
from urllib.parse import quote_plus

import django_filters
from django.core import validators
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import models
from django.db.models import Expression
from django.db.models.fields import BLANK_CHOICE_DASH
from django.db.models.functions import ExtractYear, TruncMonth
from django.db.models.lookups import Exact
from django.forms import Widget
from django.forms.renderers import BaseRenderer
from django.forms.utils import flatatt
from django.http import QueryDict
from django.utils.datastructures import MultiValueDict
from django.utils.encoding import force_str
from django.utils.html import format_html
from django.utils.safestring import SafeText, mark_safe
from django.utils.translation import gettext as _, gettext_lazy
from django_filters.fields import ChoiceField as FilterChoiceField
from wagtail.models import PageQuerySet

from cast import appsettings
from cast.search_utils import safe_fulltext_queryset


class StableDateOrderingFilter(django_filters.OrderingFilter):
    def filter(self, qs: models.QuerySet, value: list[str]) -> models.QuerySet:
        if value:
            value = [*value, "-pk"]
        return super().filter(qs, value)


class CountFacetWidget(Widget):
    data: Mapping[str, Any]

    def __init__(self, attrs: dict[str, str] | None = None):
        super().__init__(attrs)
        self.choices: list[tuple[str, str]] = []
        self._query_around: tuple[Any, str, str, str] | None = None

    def id_for_label(self, id_: str | None) -> str:
        return ""

    def value_from_datadict(  # type: ignore[override]
        self, data: Mapping[str, Iterable[Any]], files: MultiValueDict[str, UploadedFile], name: str
    ) -> str:
        data_for_super = cast(dict[str, Any], data)  # make mypy happy
        value = super().value_from_datadict(data_for_super, files, name)
        self.data = data
        return value

    def render(
        self, name: str, value: Any, attrs: dict[str, Any] | None = None, renderer: BaseRenderer | None = None
    ) -> SafeText:
        if value is None:
            value = ""
        final_attrs = self.build_attrs(self.attrs, extra_attrs=attrs)
        output = ["<div%s>" % flatatt(final_attrs)]
        options = self.render_options([value], name)
        if options:
            output.append(options)
        output.append("</div>")
        return mark_safe("\n".join(output))

    def render_options(self, selected_choices: list[str], name: str) -> str:
        selected_choices_set = {force_str(v) for v in selected_choices}
        output = []
        for option_value, option_label in self.choices:
            if isinstance(option_label, (list, tuple)):
                for option in option_label:
                    output.append(self.render_option(name, selected_choices_set, option_value, option))
            else:
                output.append(self.render_option(name, selected_choices_set, option_value, option_label))
        return "\n".join(output)

    def query_around(self, name: str) -> tuple[str, str]:
        """
        Return the query string before and after the value of this facet, which is all that
        differs between the options. Resets pagination and retains unrelated lists.
        """
        if self._query_around is None or self._query_around[0] is not self.data or self._query_around[1] != name:
            data = QueryDict("", mutable=True)
            if isinstance(self.data, QueryDict):
                data = self.data.copy()
            else:
                data.update({key: str(value) for key, value in self.data.items()})
            data.pop("page", None)
            data[name] = ""  # an active facet keeps its place
            names = list(data)
            place = names.index(name)
            parts = []
            for keys in (names[:place], names[place + 1 :]):
                part = QueryDict("", mutable=True)
                for key in keys:
                    part.setlist(key, data.getlist(key))
                parts.append(part.urlencode())
            before = f"{parts[0]}&" if parts[0] else ""
            after = f"&{parts[1]}" if parts[1] else ""
            self._query_around = (self.data, name, f"{before}{quote_plus(name)}=", after)
        return self._query_around[2], self._query_around[3]

    def render_option(self, name: str, selected_choices: set[str], option_value: str, option_label: str) -> str:
        option_value = force_str(option_value)
        if option_label == BLANK_CHOICE_DASH[0][1]:
            option_label = _("All")

        # build the option string
        before, after = self.query_around(name)
        url = f"{before}{quote_plus(option_value)}{after}"
        option_attrs, hidden_input = "", ""
        if option_value in selected_choices:
            # the current option is already selected, so add a hidden input field
            # to preserve the selection and add the class "selected" to the link
            option_attrs = flatatt({"class": "selected"})
            hidden_input = format_html('<input type="hidden" name="{}" value="{}">', name, option_value)
        return format_html(
            self.option_string(),
            attrs=mark_safe(option_attrs),
            query_string=url,
            label=force_str(option_label),
            hidden_input=hidden_input,
        )

    @staticmethod
    def option_string() -> str:
        return '<div class="cast-date-facet-item"><a{attrs} href="?{query_string}">{label}</a>{hidden_input}</div>'


def parse_date_facets(value: str) -> datetime:
    """Split into function, because it needs to be imported by the post list view."""
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value) is None:
        raise ValueError("Expected a canonical YYYY-MM date facet.")
    return datetime.strptime(value, "%Y-%m")


def date_facet_slug(month: datetime) -> str:
    """The value ``parse_date_facets`` reads back; ``strftime`` does not pad early years on every platform."""
    return f"{month.year:04d}-{month.month:02d}"


def valid_date_facet(value: str) -> str:
    """Return a date facet from a request in canonical form, or an empty string if it is none."""
    try:
        return date_facet_slug(parse_date_facets(value))
    except ValueError:
        return ""


def valid_slug_facet(value: str) -> str:
    """Return a tag or category facet from a request, or an empty string if it is no slug.

    Tags keep the letters of their name, so the slug of "Bücher" is ``bücher``.
    """
    try:
        validators.validate_unicode_slug(value)
    except ValidationError:
        return ""
    return value


DateFacetCounts = dict[datetime, int]
FacetCounts = dict[str, tuple[str, int]]
Choices = list[tuple[str, str]]


def posts_in_month(queryset: models.QuerySet, value: str) -> models.QuerySet:
    """Keep the posts of one ``YYYY-MM`` date facet."""
    year_month = parse_date_facets(value)
    in_month = queryset.filter(visible_date__month=year_month.month)
    if MINYEAR < year_month.year < MAXYEAR:
        return in_month.filter(visible_date__year=year_month.year)
    # The year lookup compares with the first and last moment of the year, which
    # leave Python's date range when SQLite converts them to another time zone.
    return in_month.filter(Exact(ExtractYear("visible_date"), year_month.year))


def count_posts_by_month(queryset: models.QuerySet) -> DateFacetCounts:
    """Return the date facets of ``queryset``: the first of each month with its number of posts."""
    rows = (
        queryset.order_by()
        .annotate(month=TruncMonth(cast(Expression, models.F("visible_date"))))
        .values("month")
        .annotate(num_posts=models.Count("pk", distinct=True))
    )
    return dict(rows.values_list("month", "num_posts"))


class DateFacetChoicesMixin:
    """Just a way to pass the facet counts to the field which displays the choice."""

    facet_counts: DateFacetCounts = {}
    extra: dict[str, Any] = {}

    @staticmethod
    def transform_facet_counts_to_choices(facet_counts: DateFacetCounts) -> Choices:
        """
        Transform the facet counts into a list of choices for the field, the newest month first.
        """
        facet_count_choices = []
        for year_month, count in sorted(facet_counts.items(), reverse=True):
            date_str = date_facet_slug(year_month)
            label = f"{date_str} ({count})"
            facet_count_choices.append((date_str, label))
        return facet_count_choices

    def set_field_choices(self, choices: Choices) -> None:
        """
        Set the choices on the field. Also remove the cached _field
        attribute so that the field is recreated with the new choices
        next time it is accessed.

        See django_filters/filters.py:Filter::field for more info.
        """
        self.extra["choices"] = choices
        self.__dict__.pop("_field", None)


class AllDateChoicesField(FilterChoiceField):
    def valid_value(self, value: str) -> bool:
        """
        Allow all values instead of explicit choices but still validate
        against parse_date_facets to make sure the facet is parseable
        into a date.
        """
        return bool(valid_date_facet(value))


class DateFacetFilter(DateFacetChoicesMixin, django_filters.filters.ChoiceFilter):
    field_class = AllDateChoicesField

    def filter(self, qs: models.QuerySet, value: str) -> models.QuerySet:
        if len(value) == 0:
            # don't filter if value is empty
            return qs
        return posts_in_month(qs, value)

    def set_facet_counts(self, queryset: models.QuerySet) -> None:
        """
        Fetch facet counts for filtered queryset and set the field
        choices to the facet counts.
        """
        self.facet_counts = count_posts_by_month(queryset)
        choices = self.transform_facet_counts_to_choices(self.facet_counts)
        self.set_field_choices(choices)


class SlugChoicesField(FilterChoiceField):
    def valid_value(self, value: str) -> bool:
        """
        Used to determine if the value provided by the user can be used
        to filter the queryset. Return early if value is not a string,
        use the slug validator to check if the value is a valid slug.
        """
        return isinstance(value, str) and bool(valid_slug_facet(value))


class CountChoicesMixin:
    """Just a way to pass the facet counts to the field which displays the choice."""

    facet_counts: FacetCounts = {}
    has_facets_with_posts: bool = False
    extra: dict[str, Any] = {}

    @staticmethod
    def transform_facet_counts_to_choices(facet_counts: FacetCounts) -> Choices:
        """
        Transform the facet counts into a list of choices for the field.
        """
        facet_count_choices = []
        for slug, (name, count) in sorted(facet_counts.items()):
            label = f"{name} ({count})"
            facet_count_choices.append((slug, label))
        return facet_count_choices

    def set_field_choices(self, choices: Choices) -> None:
        """
        Set the choices on the field. Also remove the cached _field
        attribute so that the field is recreated with the new choices
        next time it is accessed.

        Also set the has_facets_with_posts attribute to True if there
        are any choices: facets with posts, or the active facet. This is
        used to determine if the form field should be hidden.
        """
        self.extra["choices"] = choices
        self.__dict__.pop("_field", None)
        self.has_facets_with_posts = len(choices) > 0

    @property
    def hide_form_field(self) -> bool:
        """True if there are no facets containing posts and none is active."""
        return not self.has_facets_with_posts


class SlugFacetFilter(CountChoicesMixin, django_filters.filters.ChoiceFilter):
    """A facet over a model whose rows carry a slug and are assigned to posts."""

    field_class = SlugChoicesField
    post_relation: str
    # Foreign keys of the table between posts and facets
    through_post: str
    through_facet: str

    @classmethod
    def filter_posts(cls, queryset: models.QuerySet, value: str) -> models.QuerySet:
        """Keep the posts that carry the facet with this slug."""
        return queryset.filter(**{f"{cls.post_relation}__slug__in": [value]})

    @classmethod
    def count_posts(cls, queryset: models.QuerySet) -> FacetCounts:
        """Return name and number of posts by slug for every facet that ``queryset`` uses.

        Counts in the table between posts and facets, so facets without posts cost nothing.
        """
        through = queryset.model._meta.get_field(cls.post_relation).remote_field.through
        counts = (
            through._default_manager.using(queryset.db)
            .filter(**{f"{cls.through_post}__in": queryset.order_by().values("pk")})
            .order_by()
            .values_list(f"{cls.through_facet}__slug", f"{cls.through_facet}__name")
            .annotate(num_posts=models.Count(cls.through_post, distinct=True))
        )
        return {slug: (name, num_posts) for slug, name, num_posts in counts}

    def filter(self, qs: models.QuerySet, value: str) -> models.QuerySet:
        # Check if value is provided (not None and not an empty list)
        return self.filter_posts(qs, value) if value else qs

    def set_facet_counts(self, queryset: models.QuerySet) -> None:
        """
        Fetch the facet counts for all facets with post count > 0
        and set the choices on the field.
        """
        self.facet_counts = self.count_posts(queryset)
        choices = self.transform_facet_counts_to_choices(self.facet_counts)
        self.set_field_choices(choices)


class CategoryFacetFilter(SlugFacetFilter):
    post_relation = "categories"
    through_post = "post"
    through_facet = "postcategory"


class TagFacetFilter(SlugFacetFilter):
    post_relation = "tags"
    through_post = "content_object"
    through_facet = "tag"
    facet_count_key = "tags"


SLUG_FACETS: dict[Literal["tag_facets", "category_facets"], type[SlugFacetFilter]] = {
    "tag_facets": TagFacetFilter,
    "category_facets": CategoryFacetFilter,
}


def get_active_facets(filterset: "PostFilterset", request: Any) -> list[dict[str, Any]]:
    """Build list of active facet dicts with human-readable labels."""
    active: list[dict[str, Any]] = []
    facet_fields = [
        ("date_facets", _("Date")),
        ("tag_facets", _("Tag")),
        ("category_facets", _("Category")),
    ]
    for param_name, label in facet_fields:
        value = request.GET.get(param_name)
        if value and param_name in filterset.form.fields:
            # Look up display value from field choices
            field = filterset.form.fields[param_name]
            display = value  # fallback to raw value
            if hasattr(field, "choices"):
                for choice_val, choice_label in field.choices:
                    if str(choice_val) == value:
                        display = choice_label
                        break
            active.append(
                {
                    "param_name": param_name,
                    "label": str(label),
                    "display_value": display,
                }
            )
    return active


def has_active_filters(filterset: "PostFilterset", request: Any) -> bool:
    """Return True only when actual filter/search/ordering params are active."""
    if get_active_facets(filterset, request):
        return True
    if request.GET.get("search"):
        return True
    if request.GET.get("o"):
        return True
    return False


class PostFilterset(django_filters.FilterSet):
    """
    A filterset for posts. It is used to filter the posts faceted navigation
    style. The filterset facets are configured via the CAST_FILTERSET_FACETS setting.

    The main reason why this code is confusing is that the facets are used
    as the choices for the filterset fields. But the facets are only available
    if the queryset is filtered. So the choices of the fields need to be set
    after the queryset is filtered.
    """

    search = django_filters.CharFilter(field_name="search", method="fulltext_search", label=gettext_lazy("Search"))
    date = django_filters.DateFromToRangeFilter(
        field_name="visible_date",
        label=gettext_lazy("Date"),
        widget=django_filters.widgets.DateRangeWidget(attrs={"type": "date"}),  # type: ignore
    )
    # Note: this deliberately does not use ModelMultipleChoiceFilter for categories.
    #   Setting choices via the ``choices`` parameter made Django intermittently complain
    #   about models not being available before app startup, so the choices are instead
    #   populated from the facet counts (via CountChoicesMixin) after the queryset is filtered.
    category_facets = CategoryFacetFilter(
        field_name="category_facets",
        label=gettext_lazy("Categories"),
        # choices do not need to be set, since they are transported from facet counts
        # into the extra dict of the field via CountChoicesMixin
        widget=CountFacetWidget(attrs={"class": "cast-date-facet-container"}),
    )
    tag_facets = TagFacetFilter(
        field_name="tag_facets",
        label=gettext_lazy("Tags"),
        # choices do not need to be set, since they are transported from facet counts
        # into the extra dict of the field via CountChoicesMixin
        widget=CountFacetWidget(attrs={"class": "cast-date-facet-container"}),
    )
    date_facets = DateFacetFilter(
        field_name="date_facets",
        label=gettext_lazy("Date Facets"),
        widget=CountFacetWidget(attrs={"class": "cast-date-facet-container"}),
    )
    o = StableDateOrderingFilter(
        fields=(("visible_date", "visible_date"),),
        # django-filter formats the descending label eagerly, so name it lazily here.
        field_labels={"visible_date": gettext_lazy("Date"), "-visible_date": gettext_lazy("Date (descending)")},
    )

    class Meta:
        fields = appsettings.CAST_FILTERSET_FACETS

    def __init__(
        self,
        data: QueryDict | None = None,
        queryset: models.QuerySet | None = None,
    ):
        if data is None:
            data = QueryDict("")
        if queryset is None:
            from cast.models.pages import Post

            queryset = Post.objects.none()
        super().__init__(data=data, queryset=queryset)
        # Remove filters which are not configured in the settings
        configured_filters = set(appsettings.CAST_FILTERSET_FACETS)
        for filter_name in self.filters.copy().keys():
            if filter_name not in configured_filters:
                del self.filters[filter_name]
        if queryset.exists():
            self.set_facet_counts(self.qs)
        self.remove_form_fields_that_should_be_hidden()

    def set_facet_counts(self, queryset: models.QuerySet) -> None:
        facet_queryset = queryset
        self.form.is_valid()  # fills cleaned_data with the valid values
        active_values = self.form.cleaned_data
        for filter_name, post_filter in self.filters.items():
            if hasattr(post_filter, "set_facet_counts"):
                post_filter.set_facet_counts(facet_queryset)
                self.keep_active_choice(post_filter, active_values.get(filter_name))
                self.form.fields[filter_name] = post_filter.field
        # this is needed to update the bound form fields with the new choices
        delattr(self, "_form")

    @staticmethod
    def keep_active_choice(post_filter: Any, value: str | None) -> None:
        """
        Offer the active facet even if no post matches. The form carries a facet in
        the hidden input of its selected choice, so without one the next search
        would silently drop the filter.
        """
        choices = post_filter.extra["choices"]
        if value and value not in dict(choices):
            post_filter.set_field_choices([*choices, (value, f"{value} (0)")])

    def remove_form_fields_that_should_be_hidden(self) -> None:
        """
        Remove form fields which should be hidden. For example facets fields with no
        facet with count > 0 and no active facet.
        """
        for name, post_filter in self.filters.items():
            if getattr(post_filter, "hide_form_field", False):
                del self.form.fields[name]

    @staticmethod
    def fulltext_search(queryset: PageQuerySet, _name: str, value: str) -> models.QuerySet:
        return safe_fulltext_queryset(queryset, value)
