import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from wagtail.models import Page, Site

from cast.models import TemplateBaseDirectory
from example.scripts import bootstrap_example_data as bootstrap


@pytest.mark.django_db
@pytest.mark.parametrize("fail_static", [True, False])
def test_bootstrap_can_retry_after_failure(monkeypatch, fail_static):
    monkeypatch.setattr("sys.argv", ["bootstrap"])
    root = Page.get_first_root_node()
    user_model = get_user_model()
    before = (user_model.objects.count(), Page.objects.count(), TemplateBaseDirectory.objects.count())
    Site.objects.all().delete()

    def collect_static():
        if fail_static:
            raise RuntimeError("static collection failed")

    def seed_children(**kwargs):
        parent = Page.objects.get(pk=root.pk)
        first = parent.add_child(instance=Page(title="Blog"))
        second = parent.add_child(instance=Page(title="Podcast"))
        if not fail_static:
            raise RuntimeError("second child failed")
        return first, second

    monkeypatch.setattr(bootstrap, "_maybe_collectstatic", collect_static)
    monkeypatch.setattr(bootstrap, "_bootstrap_content", seed_children)
    with pytest.raises(RuntimeError, match="failed"):
        bootstrap.main()
    assert (user_model.objects.count(), Page.objects.count(), TemplateBaseDirectory.objects.count()) == before
    assert not Site.objects.exists()

    monkeypatch.setattr(bootstrap, "_maybe_collectstatic", lambda: None)
    fail_static = True
    assert bootstrap.main() == 0
    assert Page.objects.filter(slug__in=["blog", "podcast"]).count() == 2


def test_reset_requires_configured_example_database(tmp_path, settings, monkeypatch, mocker):
    example_db = tmp_path / "db.sqlite3"
    configured_db = tmp_path / "other.sqlite3"
    example_db.touch()
    configured_db.touch()
    monkeypatch.setattr(bootstrap, "__file__", str(tmp_path / "scripts" / "bootstrap_example_data.py"))
    monkeypatch.setattr("sys.argv", ["bootstrap", "--reset-db"])
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", configured_db)
    migrate = mocker.patch("django.core.management.call_command", spec=call_command)
    seed = mocker.patch.object(bootstrap, "_bootstrap_content")

    assert bootstrap.main() == 1
    assert example_db.exists()
    assert configured_db.exists()
    migrate.assert_not_called()
    seed.assert_not_called()
