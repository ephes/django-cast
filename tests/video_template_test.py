import pytest
from django.template.loader import render_to_string


@pytest.mark.parametrize(
    "poster, preload",
    [({"url": "/media/poster.jpg"}, "none"), (None, "metadata")],
    ids=["poster", "no-poster"],
)
def test_video_is_not_loaded_before_the_reader_starts_it(poster, preload):
    value = {"poster": poster, "original": {"url": "/media/video.mp4"}, "get_mime_type": "video/mp4"}

    html = render_to_string("cast/video/video.html", {"value": value})

    assert f'preload="{preload}" controls' in html
    assert ('poster="/media/poster.jpg"' in html) is bool(poster)
    assert '<source src="/media/video.mp4" type="video/mp4">' in html


@pytest.mark.parametrize("poster", [{"url": "/media/poster.jpg"}, None], ids=["poster", "no-poster"])
def test_mov_has_no_type_that_chrome_refuses(poster):
    value = {"poster": poster, "original": {"url": "/media/clip.mov"}, "get_mime_type": "video/quicktime"}

    html = render_to_string("cast/video/video.html", {"value": value})

    assert '<source src="/media/clip.mov">' in html
    assert "quicktime" not in html
