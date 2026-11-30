import pytest
from django.core.files.storage import FileSystemStorage
from wagtail.models import Page, Site

from cast.models import Audio, Podcast, Transcript
from example.scripts import create_podlove_perf_data as perf


@pytest.fixture
def site_root(db):
    return Site.objects.first().root_page


@pytest.fixture
def fixture_media(tmp_path, monkeypatch, settings):
    settings.MEDIA_ROOT = tmp_path / "public"
    monkeypatch.setattr(
        Transcript._meta.get_field("podlove"), "storage", FileSystemStorage(location=tmp_path / "transcripts")
    )
    return tmp_path


@pytest.mark.django_db
def test_failed_episode_rolls_back_fixture_and_only_removes_its_media(site_root, monkeypatch, fixture_media):
    monkeypatch.setattr("sys.argv", ["create-podlove", "--episodes", "2", "--transcripts", "1"])
    existing = fixture_media / "public" / "cast_audio" / "test.mp3"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"existing audio")

    def files():
        return {path for path in fixture_media.rglob("*") if path.is_file()}

    before = files()
    create_episode = perf.create_episode

    def fail_second_episode(**kwargs):
        episode = create_episode(**kwargs)
        if kwargs["index"] == 2:
            raise RuntimeError("second episode failed")
        return episode

    monkeypatch.setattr(perf, "create_episode", fail_second_episode)
    with pytest.raises(RuntimeError, match="second episode failed"):
        perf.main()
    assert not Podcast.objects.exists()
    assert not Audio.objects.exists()
    assert not Transcript.objects.exists()
    assert files() == before
    assert existing.read_bytes() == b"existing audio"

    monkeypatch.setattr(perf, "create_episode", create_episode)
    assert perf.main() == 0
    podcast = Podcast.objects.get(slug="show")
    assert podcast.get_children().count() == 2
    assert Audio.objects.count() == Transcript.objects.count() == 2
    assert len(files() - before) == 6


@pytest.mark.django_db
def test_slug_conflicts_only_with_site_root_children(site_root, fixture_media, monkeypatch, mocker, capsys):
    branch = site_root.add_child(instance=Page(title="Branch"))
    branch.add_child(instance=Page(title="Nested show", slug="show"))
    monkeypatch.setattr("sys.argv", ["create-podlove", "--episodes", "1", "--transcripts", "1"])

    assert perf.main() == 0
    assert site_root.get_children().filter(slug="show").exists()

    create_episode = mocker.spy(perf, "create_episode")
    assert perf.main() == 1
    assert "slug 'show' already exists" in capsys.readouterr().err
    create_episode.assert_not_called()
