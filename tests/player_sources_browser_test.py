"""Playback of the built custom player with missing, damaged and interrupted audio files, in Chromium and WebKit.

CAST_RUN_BROWSER=1 uv run pytest tests/player_sources_browser_test.py
"""

import io
import json
import mimetypes
import os
import re
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders

from .factories import EpisodeFactory

playwright_api = pytest.importorskip("playwright.sync_api", reason="Playwright is an optional dev-only dependency")
expect = playwright_api.expect
pytestmark = pytest.mark.skipif(os.environ.get("CAST_RUN_BROWSER") != "1", reason="Opt-in real browser journey")

DURATION = 20
LONG_DURATION = 600
MP3_FRAME = bytes.fromhex("fffb9000").ljust(417, b"\0")  # silence, 128 kbit/s
MP3_BYTES_PER_SECOND = len(MP3_FRAME) * 44100 // 1152
FAILED = "Playback failed. Try again."


def silence() -> bytes:
    """A readable audio file."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(bytes(2 * 8000 * DURATION))
    return buffer.getvalue()


def long_silence() -> bytes:
    """WebKit reports a broken connection as the end of the recording for MP3 files, not for WAV files."""
    return MP3_FRAME * (LONG_DURATION * 44100 // 1152)


class Site(ThreadingHTTPServer):
    """Serves pages, static files and audio. WebKit only plays audio from a server that knows ranges."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.files = {"/good.wav": silence(), "/damaged.wav": b"damaged" * 1000, "/long.mp3": long_silence()}
        # The transfer of "/long.mp3" stops here until the connection breaks.
        self.pause_at = 200 * MP3_BYTES_PER_SECOND
        self.broken = threading.Event()


class Handler(BaseHTTPRequestHandler):
    server: Site

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/interrupted.wav":
            self.close_connection = True
            return
        body = self.server.files.get(path)
        if body is None and path.startswith("/static/") and (found := finders.find(path.removeprefix("/static/"))):
            body = Path(found).read_bytes()
        content_type = mimetypes.guess_type(path)[0] or "text/html; charset=utf-8"
        requested = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        start = int(requested[1]) if requested else 0
        if body is None:
            self.send_response(404)
            body = b"missing"
        elif requested:
            end = min(int(requested[2] or len(body)), len(body) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
            body = body[start : end + 1]
        else:
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            if path == "/long.mp3" and not self.server.broken.is_set():
                sent = max(0, self.server.pause_at - start)
                self.wfile.write(body[:sent])
                if len(body) > sent:
                    self.server.broken.wait(60)
            else:
                self.wfile.write(body)
        except OSError:
            pass  # The browser has read enough.


@pytest.fixture
def media_site():
    server = Site()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.broken.set()
    server.shutdown()
    server.server_close()


@pytest.fixture(params=["chromium", "webkit"])
def page(request, media_site):
    with playwright_api.sync_playwright() as playwright:
        browser_type = getattr(playwright, request.param)
        if not Path(browser_type.executable_path).exists():
            pytest.skip(f"uv run playwright install {request.param}")
        browser = browser_type.launch()
        try:
            page = browser.new_page()
            page.route(lambda url: not url.startswith(media_site.url), lambda route: route.abort())
            yield page
        finally:
            browser.close()


def player_script() -> str:
    manifest = json.loads(Path(finders.find("cast/vite/manifest.json")).read_text())
    return f'<script type="module" src="/static/cast/vite/{manifest["src/audio/custom-player.ts"]["file"]}"></script>'


def sources(*names: str) -> list[dict[str, str]]:
    return [{"type": "audio/wav", "src": f"/{name}.wav"} for name in names]


def open_player(page, site, *names: str, query: str = "", **changes: object) -> None:
    payload = {"audioId": 1, "title": "Synthetic episode", "duration": DURATION, "permalink": "/episode/"}
    payload |= {"sources": sources(*names), "chapters": [], "transcript": None} | changes
    html = f"""<!doctype html>{player_script()}
        <script type="application/json" id="payload">{json.dumps(payload)}</script>
        <cast-audio-player data-payload="payload"></cast-audio-player>"""
    site.files["/episode/"] = html.encode()
    page.goto(f"{site.url}/episode/{query}")


def expect_failure(page) -> None:
    expect(page.locator(".cast-player__status")).to_have_text(FAILED, timeout=15000)
    expect(page.locator(".cast-player__play")).to_have_attribute("aria-label", "Play")


def expect_playback(page, *, after: float = 0) -> None:
    # Position first: the status says "Playing" for a moment before the file has loaded.
    page.wait_for_function(
        "after => document.querySelector('cast-audio-player audio').currentTime > after", arg=after, timeout=15000
    )
    expect(page.locator(".cast-player__status")).to_have_text("Playing")
    expect(page.locator(".cast-player__play")).to_have_attribute("aria-label", "Pause")


@pytest.mark.parametrize("names", [["missing"], ["damaged"], ["interrupted"], ["damaged", "missing"]])
def test_player_says_that_playback_failed_and_tries_again(page, media_site, names):
    open_player(page, media_site, *names)
    page.locator(".cast-player__play").click()
    expect_failure(page)

    # The file is back: the message promises that another try helps.
    media_site.files[f"/{names[-1]}.wav"] = media_site.files["/good.wav"]
    if names == ["interrupted"]:
        return  # always closes the connection
    page.locator(".cast-player__play").click()
    expect_playback(page)


@pytest.mark.parametrize("broken", ["missing", "damaged", "interrupted"])
def test_player_goes_on_with_the_second_source(page, media_site, broken):
    open_player(page, media_site, broken, "good", query="?t=7")
    page.evaluate(
        """() => {
            window.failures = 0;
            document.querySelector("cast-audio-player audio").addEventListener("error", () => window.failures++);
        }"""
    )
    page.locator(".cast-player__play").click()
    expect_playback(page, after=7)
    assert page.evaluate("window.failures") == 0

    page.locator(".cast-player__play").click()
    expect(page.locator(".cast-player__status")).to_have_text("Paused")


def open_long_player(page, site, start: int, **changes: object) -> None:
    changes = {"duration": LONG_DURATION, "sources": [{"type": "audio/mpeg", "src": "/long.mp3"}]} | changes
    open_player(page, site, query=f"?t={start}", **changes)


@pytest.mark.parametrize(("skip", "duration"), [(0, LONG_DURATION), (5, LONG_DURATION), (5, None)])
def test_player_continues_after_the_connection_broke(page, media_site, skip, duration):
    open_long_player(page, media_site, 190, duration=duration)
    page.locator(".cast-player__play").click()
    expect_playback(page, after=190)
    recording = media_site.files.pop("/long.mp3")  # without any answer Chromium would try for half a minute
    media_site.broken.set()
    expect_failure(page)
    stopped = page.evaluate("document.querySelector('cast-audio-player').currentTime")
    assert 190 < stopped < 205

    media_site.files["/long.mp3"] = recording
    if skip:
        page.keyboard.press("ArrowRight")
    page.locator(".cast-player__play").click()
    expect_playback(page, after=stopped + skip)
    assert page.evaluate("document.querySelector('audio').currentTime") < stopped + skip + 5


def test_player_stops_without_a_message_at_the_end(page, media_site):
    media_site.broken.set()  # the whole file comes
    open_long_player(page, media_site, LONG_DURATION - 5)
    page.locator(".cast-player__play").click()
    expect_playback(page, after=LONG_DURATION - 5)
    page.wait_for_function("document.querySelector('audio').ended", timeout=15000)
    expect(page.locator(".cast-player__status")).to_have_text("Paused")
    expect(page.locator(".cast-player__play")).to_have_attribute("aria-label", "Play")


@pytest.fixture(params=["plain", "bootstrap4"])
def episode_html(request, db, client, settings, podcast, body_with_audio, audio) -> str:
    """The page of an episode with a missing first and a readable second audio file."""
    settings.CAST_AUDIO_PLAYER = "custom"
    podcast.template_base_dir = request.param
    podcast.save()
    episode = EpisodeFactory(
        owner=podcast.owner,
        parent=podcast,
        title="Broken audio",
        slug="broken-audio",
        podcast_audio=audio,
        body=body_with_audio,
    )
    response = client.get(episode.get_url())
    assert f"cast/{request.param}/episode.html" in [template.name for template in response.templates]
    html, replaced = re.subn(
        r'"sources": \[.*?\]', f'"sources": {json.dumps(sources("missing", "good"))}', response.content.decode()
    )
    assert replaced == 1
    return html.replace("</head>", f"{player_script()}</head>")


# Django refuses the ORM once Playwright runs, so `page` has to come after `episode_html`.
def test_player_in_the_shipped_themes(episode_html, media_site, page):
    media_site.files["/episode/"] = episode_html.encode()
    page.goto(f"{media_site.url}/episode/")
    page.locator(".cast-player__play").click()
    expect_playback(page)

    media_site.files["/episode/"] = episode_html.replace("/good.wav", "/damaged.wav").encode()
    page.goto(f"{media_site.url}/episode/")
    page.locator(".cast-player__play").click()
    expect_failure(page)
    expect(page.locator(".cast-player__status")).to_be_visible()
