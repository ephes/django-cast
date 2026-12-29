from django.urls import reverse


def test_convenience_urls():
    urlconf = "cast.cast_and_wagtail_urls"
    assert reverse("cast:select-theme", urlconf=urlconf).startswith("/cast/")
    assert reverse("wagtailadmin_home", urlconf=urlconf) == "/cms/"
    # Without it, the documents in the Wagtail admin answer with an error 500.
    assert reverse("wagtaildocs_serve", args=[1, "a.txt"], urlconf=urlconf) == "/documents/1/a.txt"
    assert reverse("wagtail_serve", args=["blog/"], urlconf=urlconf) == "/blog/"
