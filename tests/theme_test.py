import copy
import shutil
import warnings
from pathlib import Path

import pytest
from django.core.checks import run_checks
from django.db.utils import OperationalError
from django.urls import reverse
from wagtail.models import Site

from cast.context_processors import DEFAULT_TEMPLATE_BASE_DIR, site_template_base_dir
from cast.models.theme import (
    _clear_template_base_dir_choices_cache,
    check_theme_soft_requirements,
    get_required_template_names,
    get_soft_required_template_names,
    get_strictly_required_template_names,
    get_template_base_dir,
    get_template_base_dir_candidates,
    get_template_base_dir_choices,
    get_template_directories,
)


@pytest.fixture
def theme_template_dir(tmp_path, settings):
    """
    Point the filesystem template loader at a throwaway directory.

    Theme discovery scans the configured template directories, so tests that
    create themes have to write into one of them.  Without this fixture they
    would write into the package source tree under ``src/cast``.
    """
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    templates = copy.deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"] = [str(template_dir)]
    settings.TEMPLATES = templates  # rebuilds the template engines
    _clear_template_base_dir_choices_cache()
    try:
        yield template_dir
    finally:
        _clear_template_base_dir_choices_cache()


def create_new_theme(template_dir: Path, name, invalid=False, include_soft_required=True):
    new_base_dir = template_dir / "cast" / name
    new_base_dir.mkdir(parents=True, exist_ok=True)

    required_names = get_strictly_required_template_names()
    if invalid:
        required_names = required_names[:-2]  # remove a required name to make it invalid

    for template_name in required_names:
        path = new_base_dir / template_name
        path.touch()

    if include_soft_required and not invalid:
        for template_name in get_soft_required_template_names():
            path = new_base_dir / template_name
            path.touch()

    return new_base_dir


def test_get_template_base_dir_choices(theme_template_dir):
    def get_choice_values():
        _clear_template_base_dir_choices_cache()
        return {choice[0] for choice in get_template_base_dir_choices()}

    # make sure the theme we create is not already there
    choices = get_choice_values()
    theme_name = "foobar"
    assert theme_name not in choices

    # create an invalid theme
    invalid_name = "invalid"
    invalid_base_dir = create_new_theme(theme_template_dir, invalid_name, invalid=True)
    choices_with_invalid_theme = get_choice_values()
    assert invalid_name not in choices_with_invalid_theme
    shutil.rmtree(invalid_base_dir)  # cleanup

    # create a valid new theme
    created_base_dir = create_new_theme(theme_template_dir, theme_name)
    choices_with_new_theme = get_choice_values()
    assert theme_name in choices_with_new_theme

    shutil.rmtree(created_base_dir)  # cleanup
    assert not created_base_dir.exists()


def test_get_template_base_dir_candidates_empty_required_names():
    assert len(get_template_base_dir_candidates([], required_template_names=[])) == 0


def test_get_template_directories_no_compatible_loaders(mocker):
    class FakeLoader:
        pass

    class FakeEngine:
        template_loaders = [FakeLoader()]

    class FakeContainer:
        engine = FakeEngine()

    mocker.patch("cast.models.theme.engines.all", return_value=[FakeContainer()])
    assert get_template_directories() == []


def test_cast_custom_theme_settings_show_up(settings):
    theme_name, theme_display = "my_theme", "My Theme"

    # make sure the custom theme is added to the choices
    settings.CAST_CUSTOM_THEMES = [(theme_name, theme_display)]
    custom_choices = get_template_base_dir_choices()
    assert (theme_name, theme_display) in custom_choices

    # make sure you cannot add predefined themes twice
    _clear_template_base_dir_choices_cache()
    settings.CAST_CUSTOM_THEMES.append((theme_name, theme_display))
    assert len(get_template_base_dir_choices()) == len(custom_choices)


@pytest.mark.django_db
def test_context_processors_site_template_base_dir(rf):
    request = rf.get("/")
    context = site_template_base_dir(request)
    assert context["cast_site_template_base_dir"] == "bootstrap4"
    assert context["cast_base_template"] == "cast/bootstrap4/base.html"


@pytest.mark.django_db
def test_context_processors_get_site_template_base_dir_from_request(rf):
    request = rf.get("/")
    request.cast_site_template_base_dir = "plain"
    context = site_template_base_dir(request)
    assert context["cast_site_template_base_dir"] == "plain"
    assert context["cast_base_template"] == "cast/plain/base.html"


def test_get_template_base_dir_override(simple_request):
    simple_request.cast_template_base_dir = "plain"
    assert get_template_base_dir(simple_request, "bootstrap4") == "plain"


def test_get_template_base_dir_query_param_overrides_session(rf):
    request = rf.get("/?theme=plain")
    request.session = {"template_base_dir": "bootstrap4"}
    assert get_template_base_dir(request, "bootstrap4") == "plain"


def test_get_template_base_dir_template_param_overrides_session(rf):
    request = rf.get("/?template_base_dir=plain")
    request.session = {"template_base_dir": "bootstrap4"}
    assert get_template_base_dir(request, "bootstrap4") == "plain"


def test_get_template_base_dir_override_still_wins_over_query_param(simple_request):
    simple_request.cast_template_base_dir = "plain"
    simple_request.GET = {"theme": "bootstrap4"}
    assert get_template_base_dir(simple_request, "bootstrap4") == "plain"


def test_get_template_base_dir_ignores_invalid_query_param(rf):
    request = rf.get("/?template_base_dir=missing-theme")
    request.session = {"template_base_dir": "plain"}
    assert get_template_base_dir(request, "bootstrap4") == "plain"


@pytest.mark.django_db
def test_get_select_theme_view(client):
    url = reverse("cast:select-theme")
    response = client.get(url)
    assert response.status_code == 200
    select_template_name = response.templates[0].name
    assert select_template_name == "cast/select_theme_page.html"
    # A theme does not know the classes of this page, so it brings its own look, without weight.
    assert ":where(" in response.content.decode()


@pytest.mark.django_db
def test_get_select_theme_view_htmx(client):
    url = reverse("cast:select-theme")
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    select_template_name = response.templates[0].name
    assert select_template_name.endswith("/select_theme.html")


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("own_selector", [False, True])
def test_htmx_selector_optional_fragment(client, theme_template_dir, method, own_selector):
    theme_dir = create_new_theme(theme_template_dir, "minimal")
    if own_selector:
        (theme_dir / "select_theme.html").write_text("Custom selector {{ theme_form }}")
    session = client.session
    session["template_base_dir"] = "minimal"
    session.save()
    url = reverse("cast:select-theme")
    response = getattr(client, method)(url, {"template_base_dir": "invalid", "next": "/"}, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    expected = "cast/minimal/select_theme.html" if own_selector else "cast/plain/select_theme.html"
    assert response.templates[0].name == expected
    if method == "post":
        assert "template_base_dir" in response.context["theme_form"].errors
    assert client.session["template_base_dir"] == "minimal"


@pytest.mark.django_db
def test_post_select_theme_view_invalid(client):
    # Given an invalid theme and a next url
    url = reverse("cast:select-theme")
    theme, next_url = "invalid", "/next-url/"
    # When we post to the select theme view
    response = client.post(
        url,
        {
            "template_base_dir": theme,
            "next": next_url,
        },
    )
    # Then we are not redirected to the next url and the theme is not stored in the session
    # and the form was invalid and has an error for the invalid field
    assert response.status_code == 200
    assert "template_base_dir" not in client.session
    assert "template_base_dir" in response.context["theme_form"].errors


@pytest.mark.django_db
def test_post_select_theme_view_happy(client):
    # Given plain as theme and a next url
    url = reverse("cast:select-theme")
    theme, next_url = "plain", "/next-url/"
    # When we post to the select theme view
    response = client.post(
        url,
        {
            "template_base_dir": theme,
            "next": next_url,
        },
    )
    # Then we are redirected to the next url and the theme is stored in the session
    assert response.status_code == 302
    assert next_url == response.url
    assert client.session["template_base_dir"] == "plain"


@pytest.mark.django_db
def test_post_select_theme_view_rejects_external_next(client):
    url = reverse("cast:select-theme")
    response = client.post(
        url,
        {
            "template_base_dir": "plain",
            "next": "https://example.com/phishing",
        },
    )
    assert response.status_code == 302
    assert response.url == url
    assert client.session["template_base_dir"] == "plain"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_next",
    [
        "//evil.com",
        "//evil.com/path",
        "javascript:alert(1)",
        "\\\\evil.com",
        "///evil.com",
    ],
)
def test_post_select_theme_view_rejects_bypass_attempts(client, bad_next):
    url = reverse("cast:select-theme")
    response = client.post(
        url,
        {
            "template_base_dir": "plain",
            "next": bad_next,
        },
    )
    assert response.status_code == 302
    assert response.url == url
    assert client.session["template_base_dir"] == "plain"


@pytest.mark.django_db
@pytest.mark.parametrize("payload", [{"template_base_dir": "plain", "next": ""}, {"template_base_dir": "plain"}])
def test_post_select_theme_view_uses_fallback_for_empty_or_missing_next(client, payload):
    url = reverse("cast:select-theme")
    response = client.post(url, payload)
    assert response.status_code == 302
    assert response.url == url
    assert client.session["template_base_dir"] == "plain"


@pytest.mark.django_db
def test_non_existent_theme_returns_default(rf):
    """
    Make sure that if there are no sites and the template base dir does not exist,
    the default is returned.
    """
    Site.objects.all().delete()  # make sure there are no sites
    request = rf.get("/")
    context = site_template_base_dir(request)
    assert context["cast_site_template_base_dir"] == DEFAULT_TEMPLATE_BASE_DIR


def test_get_template_base_dir_choices_cache(mocker):
    """Verify that get_template_base_dir_choices caches after the first call."""
    mock_get_dirs = mocker.patch("cast.models.theme.get_template_directories", return_value=[])
    first = get_template_base_dir_choices()
    second = get_template_base_dir_choices()
    assert first == second
    assert first is not second  # returns fresh list copy each time
    assert mock_get_dirs.call_count == 1


def test_clear_template_base_dir_choices_cache(mocker):
    """Verify that _clear_template_base_dir_choices_cache resets the cache."""
    mock_get_dirs = mocker.patch("cast.models.theme.get_template_directories", return_value=[])
    get_template_base_dir_choices()
    _clear_template_base_dir_choices_cache()
    get_template_base_dir_choices()
    assert mock_get_dirs.call_count == 2


@pytest.mark.django_db
def test_context_processor_provides_theme_keys(rf):
    """Context processor should provide all theme-switching keys."""
    request = rf.get("/some-page/")
    context = site_template_base_dir(request)
    assert "template_base_dir" in context
    assert "theme_form" in context
    assert "template_base_dir_choices" in context
    assert "next_url" in context
    assert "has_selectable_themes" in context
    assert context["next_url"] == "/some-page/"
    assert context["template_base_dir"] == "bootstrap4"
    assert isinstance(context["has_selectable_themes"], bool)


@pytest.mark.django_db
def test_context_processor_theme_keys_no_site(rf):
    """When no site exists, theme keys should still be present with defaults."""
    Site.objects.all().delete()
    request = rf.get("/")
    context = site_template_base_dir(request)
    assert context["template_base_dir"] == DEFAULT_TEMPLATE_BASE_DIR
    assert "theme_form" in context
    assert "template_base_dir_choices" in context
    assert "next_url" in context
    assert "has_selectable_themes" in context


@pytest.mark.django_db
def test_context_processor_respects_query_param(rf):
    """Query parameter ?theme= should override the site default."""
    request = rf.get("/?theme=plain")
    request.session = {}
    context = site_template_base_dir(request)
    assert context["template_base_dir"] == "plain"


@pytest.mark.django_db
def test_context_processor_respects_session(rf):
    """Session value should override the site default."""
    request = rf.get("/")
    request.session = {"template_base_dir": "plain"}
    context = site_template_base_dir(request)
    assert context["template_base_dir"] == "plain"


@pytest.mark.django_db
def test_context_processor_survives_db_error(rf, mocker):
    """Context processor must not 500 even when the DB raises OperationalError."""
    mocker.patch(
        "cast.context_processors.TemplateBaseDirectory.for_request",
        side_effect=OperationalError("connection refused"),
    )
    request = rf.get("/")
    context = site_template_base_dir(request)
    assert context["cast_site_template_base_dir"] == DEFAULT_TEMPLATE_BASE_DIR
    assert context["template_base_dir"] == DEFAULT_TEMPLATE_BASE_DIR


@pytest.mark.django_db
def test_context_processor_survives_get_template_base_dir_error(rf, mocker):
    """When get_template_base_dir raises, fall back to site_template_base_dir_name."""
    mocker.patch(
        "cast.context_processors.get_template_base_dir",
        side_effect=OperationalError("connection refused"),
    )
    request = rf.get("/")
    request.cast_site_template_base_dir = "bootstrap4"
    context = site_template_base_dir(request)
    assert context["template_base_dir"] == "bootstrap4"


def test_choices_cache_is_stale_after_settings_change(settings, mocker):
    """Cache is process-lifetime: new themes added after first call are invisible until cleared."""
    mocker.patch("cast.models.theme.get_template_directories", return_value=[])
    first = get_template_base_dir_choices()
    settings.CAST_CUSTOM_THEMES = [("new_runtime_theme", "New Runtime Theme")]
    second = get_template_base_dir_choices()
    # second call returns the cached result — "new_runtime_theme" is NOT visible
    assert first == second
    assert ("new_runtime_theme", "New Runtime Theme") not in second
    # only after explicit cache clear does the new theme appear
    _clear_template_base_dir_choices_cache()
    third = get_template_base_dir_choices()
    assert ("new_runtime_theme", "New Runtime Theme") in third


def test_strictly_required_is_subset_of_required():
    """Strictly required templates must be a subset of all required templates."""
    strictly = set(get_strictly_required_template_names())
    full = set(get_required_template_names())
    assert strictly.issubset(full)
    assert strictly != full  # soft-required adds more


def test_soft_required_does_not_overlap_strictly_required():
    """Soft-required and strictly-required sets must be disjoint."""
    strictly = set(get_strictly_required_template_names())
    soft = set(get_soft_required_template_names())
    assert strictly.isdisjoint(soft)


def test_required_is_union_of_strictly_and_soft():
    """get_required_template_names() == strictly + soft."""
    full = get_required_template_names()
    combined = get_strictly_required_template_names() + get_soft_required_template_names()
    assert full == combined


def test_check_theme_soft_requirements_all_present(tmp_path):
    """No warnings when all soft-required templates exist."""
    theme_dir = tmp_path / "my_theme"
    theme_dir.mkdir()
    for name in get_soft_required_template_names():
        (theme_dir / name).touch()
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        missing = check_theme_soft_requirements(theme_dir)
    assert missing == []
    assert len(w) == 0


def test_check_theme_soft_requirements_some_missing(tmp_path):
    """DeprecationWarning emitted for each missing soft-required template."""
    theme_dir = tmp_path / "incomplete_theme"
    theme_dir.mkdir()
    # Only create base.html — the rest are missing
    (theme_dir / "base.html").touch()
    expected_missing = [n for n in get_soft_required_template_names() if n != "base.html"]
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        missing = check_theme_soft_requirements(theme_dir)
    assert missing == expected_missing
    assert len(w) == len(expected_missing)
    assert all(issubclass(warning.category, DeprecationWarning) for warning in w)


def test_theme_discovery_still_finds_theme_missing_soft_required(theme_template_dir):
    """Themes missing soft-required templates are still discovered (with warnings)."""
    create_new_theme(theme_template_dir, "soft_missing", include_soft_required=False)
    _clear_template_base_dir_choices_cache()
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        choices = {choice[0] for choice in get_template_base_dir_choices()}
    assert "soft_missing" in choices
    # At least one DeprecationWarning should have been emitted
    deprecation_warnings = [x for x in w if issubclass(x.category, DeprecationWarning)]
    assert len(deprecation_warnings) > 0


def theme_contract_warnings():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return [message for message in run_checks(tags=["cast"]) if message.id == "cast.W002"]


def test_theme_contract_reports_discovered_missing_base(theme_template_dir):
    theme_dir = create_new_theme(theme_template_dir, "missing_base")
    (theme_dir / "base.html").unlink()
    # Warm discovery under the normal ignored-warning filter: the system check
    # must still diagnose the theme even after its choices are cached.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        get_template_base_dir_choices()
    messages = theme_contract_warnings()
    assert len(messages) == 1
    assert "missing_base" in messages[0].msg
    assert "base.html" in messages[0].msg
    assert "select_theme.html" not in messages[0].msg


def test_theme_contract_complete_without_optional_selector(theme_template_dir):
    create_new_theme(theme_template_dir, "complete")
    assert theme_contract_warnings() == []


def test_theme_contract_configured_theme_uses_template_loader(settings):
    settings.CAST_CUSTOM_THEMES = [("memory_theme", "Memory theme")]
    names = ["plain", "bootstrap4", "memory_theme"]
    templates = {
        f"cast/{theme}/{name}": ""
        for theme in names
        for name in get_required_template_names()
        if theme != "memory_theme" or name != "base.html"
    }
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", templates)]},
        }
    ]
    messages = theme_contract_warnings()
    assert len(messages) == 1
    assert "memory_theme" in messages[0].msg
    assert "base.html" in messages[0].msg


def test_theme_contract_reports_template_syntax_error(theme_template_dir):
    theme_dir = create_new_theme(theme_template_dir, "broken")
    (theme_dir / "base.html").write_text("{% invalid_tag %}")
    messages = theme_contract_warnings()
    assert len(messages) == 1
    assert "broken" in messages[0].msg
    assert "base.html" in messages[0].msg
    assert "cannot load" in messages[0].msg


def test_theme_contract_deduplicates_choices(theme_template_dir, mocker):
    theme_dir = create_new_theme(theme_template_dir, "duplicated")
    (theme_dir / "base.html").unlink()
    mocker.patch(
        "cast.models.theme.get_template_base_dir_choices",
        return_value=[
            ("duplicated", "First"),
            ("duplicated", "Second"),
        ],
    )
    assert len(theme_contract_warnings()) == 1


@pytest.mark.parametrize("languages", [("en", "de"), ("de", "en")])
def test_theme_choices_translate_on_each_call(theme_template_dir, mocker, settings, languages):
    from django.utils.translation import gettext, gettext_lazy, override

    from cast.models import theme
    from cast.models.theme import TemplateName

    # Use a message with translations in Django's shipped catalogs.
    mocker.patch.object(TemplateName.PLAIN, "_label_", gettext_lazy("Yes"))
    settings.CAST_CUSTOM_THEMES = [("custom", gettext_lazy("No"))]
    scan = mocker.spy(theme, "get_template_base_dir_candidates")
    for language in languages:
        with override(language):
            choices = dict(get_template_base_dir_choices())
            assert choices["plain"] == gettext("Yes")
            assert choices["custom"] == gettext("No")
    assert scan.call_count == 1


def test_theme_discovery_prunes_unrelated_and_nested_trees(tmp_path, mocker):
    roots = [tmp_path / "first", tmp_path / "second"]
    for root in roots:
        create_new_theme(root, "zeta")
        create_new_theme(root, "alpha")
        create_new_theme(root / "irrelevant" / "deep", "hidden")
        create_new_theme(root / "cast" / "zeta" / "nested", "hidden_nested")
    missing = tmp_path / "missing"
    iterdir = mocker.spy(Path, "iterdir")
    glob = mocker.spy(Path, "glob")
    assert get_template_base_dir_candidates([*reversed(roots), missing]) == ["alpha", "zeta"]
    assert [call.args[0] for call in iterdir.call_args_list] == [root / "cast" for root in reversed(roots)]
    glob.assert_not_called()
    assert get_template_base_dir_candidates(roots) == ["alpha", "zeta"]


def test_theme_discovery_rejects_directory_at_required_template(tmp_path):
    template = create_new_theme(tmp_path, "candidate") / "post.html"
    template.unlink()
    template.mkdir()

    assert get_template_base_dir_candidates([tmp_path]) == []


def test_theme_discovery_warns_about_directory_at_soft_required_template(theme_template_dir):
    template = create_new_theme(theme_template_dir, "candidate") / "base.html"
    template.unlink()
    template.mkdir()

    with pytest.warns(DeprecationWarning, match="candidate.*base.html"):
        assert "candidate" in get_template_base_dir_candidates([theme_template_dir])
    messages = theme_contract_warnings()
    assert len(messages) == 1
    assert "candidate/base.html" in messages[0].msg


def test_theme_discovery_accepts_symlink_to_template_file(tmp_path):
    theme_dir = create_new_theme(tmp_path, "linked")
    template = theme_dir / "post.html"
    target = tmp_path / "post.html"
    template.rename(target)
    template.symlink_to(target)

    assert get_template_base_dir_candidates([tmp_path]) == ["linked"]
