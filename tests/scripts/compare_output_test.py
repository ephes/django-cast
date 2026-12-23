from scripts.compare_output import differences, normalize


def test_normalize_hides_only_what_differs_in_every_response():
    page = b'<input name="csrfmiddlewaretoken" value="%s"><input name="timestamp" value="%s"><p>1766500000</p>'
    first, second = normalize(page % (b"a" * 64, b"1766500000")), normalize(page % (b"b" * 64, b"1766500001"))
    assert first == second
    assert b"<p>1766500000</p>" in first


def test_normalize_ignores_the_time_of_empty_feeds_only():
    empty = b"<feed><updated>%s</updated></feed>"
    filled = b"<feed><updated>%s</updated><entry><updated>x</updated></entry></feed>"
    assert normalize(empty % b"now") == normalize(empty % b"later")
    assert normalize(filled % b"now") != normalize(filled % b"later")
    podcast = b'<rss xmlns:itunes="x"><lastBuildDate>%s</lastBuildDate></rss>'
    assert normalize(podcast % b"published") != normalize(podcast % b"changed")


def test_differences_name_status_header_content_and_missing_addresses():
    same = (200, {"Vary": "Cookie"}, b"<p>same</p>")
    old = {("/same/", ""): same, ("/text/", ""): same, ("/header/", ""): same, ("/gone/", ""): same}
    new = {
        ("/same/", ""): same,
        ("/text/", ""): (200, {"Vary": "Cookie"}, b"<p>changed</p>"),
        ("/header/", ""): (200, {}, b"<p>same</p>"),
        ("/status/", ""): (500, {}, b""),
    }
    found = {url: diff for (url, _extra), diff in differences(old, new)}
    assert set(found) == {"/text/", "/header/", "/gone/", "/status/"}
    assert "+<p>changed</p>" in found["/text/"]
    assert "-{'Vary': 'Cookie'}" in found["/header/"]
    assert list(differences(old, old)) == []
