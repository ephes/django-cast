import pytest
from django.template.loader import render_to_string

from cast.models.video import PlayableVideo


@pytest.mark.parametrize(
    "poster, preload",
    [({"url": "/media/poster.jpg"}, "none"), (None, "metadata")],
    ids=["poster", "no-poster"],
)
def test_video_is_not_loaded_before_the_reader_starts_it(poster, preload):
    value = {"poster": poster, "playable": {"url": "/media/video.mp4", "mime_type": "video/mp4"}}

    html = render_to_string("cast/video/video.html", {"value": value})

    assert f'preload="{preload}" controls' in html and "aspect-ratio" not in html
    assert ('poster="/media/poster.jpg"' in html) is bool(poster)
    assert '<source src="/media/video.mp4" type="video/mp4">' in html


@pytest.mark.parametrize("poster", [{"url": "/media/poster.jpg"}, None], ids=["poster", "no-poster"])
def test_a_video_with_known_size_reserves_its_place(poster, settings):
    settings.USE_THOUSAND_SEPARATOR = True
    value = {"poster": poster, "playable": PlayableVideo("/media/video.mp4", "video/mp4", 1080, 1920)}

    html = render_to_string("cast/video/video.html", {"value": value})

    # As wide as the themes show it at a height of 800 pixels.
    assert 'width="450" style="aspect-ratio: auto 1080 / 1920"' in html
    assert PlayableVideo("/media/video.mp4", "video/mp4", 1280, 720).layout_width == 1280


@pytest.mark.parametrize("poster", [{"url": "/media/poster.jpg"}, None], ids=["poster", "no-poster"])
def test_mov_has_no_type_that_chrome_refuses(poster):
    value = {"poster": poster, "playable": {"url": "/media/clip.mov", "mime_type": "video/quicktime"}}

    html = render_to_string("cast/video/video.html", {"value": value})

    assert '<source src="/media/clip.mov">' in html
    assert "quicktime" not in html


@pytest.mark.parametrize("poster", [{"url": "/media/poster.jpg"}, None], ids=["poster", "no-poster"])
@pytest.mark.parametrize(
    "is_active, text", [(True, "The video will be here soon."), (False, "This video cannot be played.")]
)
def test_a_video_that_nobody_may_play_yet_shows_its_poster(poster, is_active, text):
    value = {"poster": poster, "playable": None, "web_rendition": {"is_active": is_active}}

    html = render_to_string("cast/video/video.html", {"value": value})

    assert text in html and "<source" not in html and "controls" not in html
    assert ('poster="/media/poster.jpg"' in html) is bool(poster)
