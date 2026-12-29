"""Turn a post into mail content: simple HTML for mail clients and a plain-text version of the same content.

The post is rendered like a feed entry with the built-in ``plain`` theme, so every block a
project adds works as soon as it renders in feeds. Mail clients know neither ``<picture>`` nor scripts,
players or stylesheets; :class:`_MailContent` keeps the few tags they handle and drops the rest.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest
from django.utils.html import escape
from django.utils.translation import gettext as _

from cast.models.theme import TemplateName
from cast.presenters import render_post_description

if TYPE_CHECKING:
    from wagtail.models import Site

    from cast.models import Post

# Gmail cuts mails off at about 102 KB of HTML, together with the unsubscribe link at the end.
# The rest is room for the mail template around the content.
MAX_CONTENT_BYTES = 80_000
# Width of the text column in the mail templates; no image is shown wider.
MAX_IMAGE_WIDTH = 600
# Twice the column is sharp on high-resolution screens; larger files only cost loading time.
MAX_IMAGE_FILE_WIDTH = 2 * MAX_IMAGE_WIDTH

_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCKS = _HEADINGS | frozenset(
    "address article aside blockquote dd details div dl dt figcaption figure footer li main nav ol p pre section "
    "summary table tr ul".split()
)
# These keep their name in the mail; other blocks become a plain <div>, other inline tags only leave their text.
_KEPT = _HEADINGS | frozenset(
    "a b blockquote code dd del dl dt em i li ol p pre s strong sub sup table tbody td th thead tr u ul".split()
)
_DROPPED = frozenset("datalist dialog head header noscript object script select style svg template textarea".split())
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_STYLES = {
    "blockquote": "margin: 1em 0; padding-left: 1em; border-left: 3px solid #cccccc;",
    "code": "font-family: Consolas, Menlo, monospace;",
    # Below the title, which the mail templates set at 1.4em.
    "h1": "font-size: 1.25em;",
    "h2": "font-size: 1.25em;",
    "h3": "font-size: 1.1em;",
    "pre": "padding: 0.75em; border: 1px solid #cccccc; font-family: Consolas, Menlo, monospace; "
    "font-size: 0.875em; white-space: pre-wrap; overflow-wrap: anywhere;",
}
_IMAGE_STYLE = "max-width: 100%; height: auto; border: 0;"
# The plain theme's galleries are lists; in the mail their thumbnails stand side by side.
_GALLERY_CLASSES = frozenset({"cast-gallery-list", "cast-gallery-item"})
_GALLERY_ITEM_STYLE = "display: inline-block; max-width: 200px; margin: 0 8px 8px 0; vertical-align: top;"
_LINK_SCHEMES = frozenset({"http", "https", "mailto", "tel"})
_KEPT_ATTRIBUTES = {"ol": ("start",), "td": ("colspan", "rowspan"), "th": ("colspan", "rowspan")}


@dataclass(frozen=True)
class MailContent:
    html: str
    text: str
    truncated: bool = False


class _SiteRequest(HttpRequest):
    """An anonymous visitor's request to a site, for rendering in a background task.

    The host comes from the Wagtail site record, like all other links of a mail.
    """

    htmx = False

    def __init__(self, site: Site, path: str) -> None:
        super().__init__()
        self._root = urlsplit(site.root_url)
        self.method = "GET"
        self.path = self.path_info = path
        self.META = {"SERVER_NAME": site.hostname, "SERVER_PORT": str(site.port)}
        self.user = AnonymousUser()
        self.cast_template_base_dir = TemplateName.PLAIN.value

    def _get_scheme(self) -> str:
        return self._root.scheme

    def get_host(self) -> str:
        return self._root.netloc


def _largest_source(attributes: dict[str, str]) -> tuple[str, int | None]:
    """Return the best image file for a mail and the width to show it with."""
    source, shown = attributes.get("src", ""), None
    if (width := attributes.get("width", "")).isdecimal():
        shown = int(width)
    file_width = 0
    for candidate in attributes.get("srcset", "").split(", "):
        url, _separator, descriptor = candidate.strip().rpartition(" ")
        number = descriptor.removesuffix("w")
        if url and number.isdecimal() and file_width < int(number) <= MAX_IMAGE_FILE_WIDTH:
            source, file_width = url, int(number)
    if file_width:
        # Half the file's width looks sharp everywhere and makes gallery thumbnails large enough to recognise.
        shown = max(shown or 0, file_width // 2)
    return source, min(shown, MAX_IMAGE_WIDTH) if shown else None


class _MailContent(HTMLParser):
    """Write simplified HTML and plain text side by side, so that both contain and omit the same things."""

    def __init__(self, base_url: str, max_bytes: int | None = None) -> None:
        super().__init__()
        self.base_url = base_url
        self.max_bytes = max_bytes
        self.size = 0
        self.truncated = False
        self.html: list[str] = []
        # Open tags as (name in the source, name in the mail); None stands for a tag the mail leaves out.
        self.open_tags: list[tuple[str, str | None]] = []
        self.dropping: str | None = None
        self.dropped_depth = 0
        # Open links as [address, where the text starts in the running line]; None once that line is finished.
        self.links: list[list[Any]] = []
        # Plain text: finished lines, the running line, and what is around it.
        self.lines: list[str] = []
        self.line = ""
        self.bullets: list[str | int] = []
        self.pending_bullet = ""

    # HTML output

    def _write(self, markup: str, *, closing: str = "") -> bool:
        """Append markup unless the mail would get too long; then nothing more is added.

        ``closing`` is what follows later in any case: the closing tag and the line break of ``_tidy``.
        """
        size = len(f"{markup}{closing}".encode())
        if self.max_bytes is not None and self.size + size > self.max_bytes:
            self.truncated = True
        if self.truncated:
            return False
        self.size += size
        self.html.append(markup)
        return True

    def _in_pre(self) -> bool:
        return any(name == "pre" for name, _written in self.open_tags)

    def _absolute(self, url: str) -> str:
        """Return an absolute URL a mail may contain, or an empty string."""
        try:
            absolute = urljoin(self.base_url, url.strip())
            return absolute if urlsplit(absolute).scheme in _LINK_SCHEMES else ""
        except ValueError:
            return ""

    # Plain-text output

    def _indent(self) -> str:
        quotes = sum(name == "blockquote" for name, _written in self.open_tags)
        return "> " * quotes + "  " * max(len(self.bullets) - 1, 0)

    def _end_line(self, *, gap: bool = False) -> None:
        """Finish the running line; ``gap`` asks for an empty line before the next one."""
        text = self.line if self._in_pre() else " ".join(self.line.split())
        self.line = ""
        if text.strip():
            bullet = self.pending_bullet or ("  " if self.bullets else "")
            self.pending_bullet = ""
            for link in self.links:
                link[1] = None
            indent = self._indent()
            for number, line in enumerate(text.strip("\n").split("\n")):
                self.lines.append(f"{indent}{bullet if not number else ' ' * len(bullet)}{line}".rstrip())
        if gap and not self.bullets and self.lines and self.lines[-1]:
            self.lines.append("")

    # Parser events

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.truncated:
            return
        if self.dropping is not None:
            self.dropped_depth += tag == self.dropping
            return
        attributes = {name: value or "" for name, value in attrs}
        hidden = "hidden" in dict(attrs) or attributes.get("aria-hidden") == "true"
        # Its text only describes the moment of sending.
        is_pending_video = "cast-video-pending" in attributes.get("class", "").split()
        if (tag in {"video", "audio", "iframe"} or is_pending_video) and not hidden:
            self._media_link("video" if is_pending_video else tag)
        if tag in _VOID:
            if not hidden:
                self._void(tag, attributes)
        elif hidden or is_pending_video or tag in _DROPPED or tag in {"video", "audio", "iframe"}:
            self.dropping, self.dropped_depth = tag, 1
        else:
            self._open(tag, attributes)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def _void(self, tag: str, attributes: dict[str, str]) -> None:
        if tag == "img":
            self._image(attributes)
        elif tag == "br":
            if self._write("<br>"):
                self._end_line()
        elif tag == "hr" and self._write("<hr>", closing="\n"):
            self._end_line(gap=True)
            self.line = "* * *"
            self._end_line(gap=True)

    def _image(self, attributes: dict[str, str]) -> None:
        source, width = _largest_source(attributes)
        alt = " ".join(attributes.get("alt", "").split())
        # Placeholders, inlined files and images without a JPEG have no address a mail client would load.
        url = self._absolute(source) if source else ""
        if not url:
            if alt:
                self.handle_data(f"[{alt}]")
            return
        size = f' width="{width}"' if width else ""
        if self._write(f'<img src="{escape(url)}" alt="{escape(alt)}"{size} style="{_IMAGE_STYLE}">'):
            self.line += f"[{alt or _('Image')}]"

    def _media_link(self, tag: str) -> None:
        """Mail clients play nothing, so link to the post where the player is."""
        label = {
            "video": _("Watch the video on the website"),
            "audio": _("Listen to the audio on the website"),
        }.get(tag, _("Open the embedded content on the website"))
        self._end_line(gap=True)
        if self._write(f'<p><a href="{escape(self.base_url)}">{escape(label)}</a></p>', closing="\n"):
            self.line = f"{label} ({self.base_url})"
            self._end_line(gap=True)

    def _open(self, tag: str, attributes: dict[str, str]) -> None:
        if tag in _BLOCKS:
            self._end_line(gap=tag not in {"li", "tr"})
        name: str | None = "div" if tag in _BLOCKS else None
        if tag in _KEPT:
            # The mail template already has the title as its only first-level heading.
            name = "h2" if tag == "h1" else tag
        in_gallery = not _GALLERY_CLASSES.isdisjoint(attributes.get("class", "").split())
        if in_gallery:
            name = "div"
        markup = ""
        if tag == "a":
            url = self._absolute(attributes["href"]) if attributes.get("href") else ""
            self.links.append([url, len(self.line)])
            if url:
                markup = f'<a href="{escape(url)}">'
            else:
                name = None
        elif name is not None:
            kept = "".join(
                f' {key}="{attributes[key]}"'
                for key in _KEPT_ATTRIBUTES.get(tag, ())
                if attributes.get(key, "").isdecimal()
            )
            style = "" if tag == "code" and self._in_pre() else _STYLES.get(tag, "")
            if in_gallery and tag == "li":
                style = _GALLERY_ITEM_STYLE
            markup = f"<{name}{kept}" + (f' style="{style}">' if style else ">")
        if markup and not self._write(markup, closing=f"</{name}>\n"):
            return
        self.open_tags.append((tag, name))
        if tag in {"ul", "ol"}:
            start = attributes.get("start", "")
            self.bullets.append("-" if tag == "ul" else int(start) if start.isdecimal() else 1)
        elif tag == "li" and self.bullets:
            bullet = self.bullets[-1]
            self.pending_bullet = "- " if isinstance(bullet, str) else f"{bullet}. "
            if isinstance(bullet, int):
                self.bullets[-1] = bullet + 1

    def handle_endtag(self, tag: str) -> None:
        if self.truncated:
            return
        if self.dropping is not None:
            self.dropped_depth -= tag == self.dropping
            if not self.dropped_depth:
                self.dropping = None
            return
        if any(name == tag for name, _written in self.open_tags):
            while self._close_last() != tag:
                pass

    def _close_last(self) -> str:
        tag, name = self.open_tags[-1]
        if tag == "a":
            self._close_link()
        elif tag in _BLOCKS:
            self._end_line(gap=tag not in {"li", "tr"})
        elif tag in {"td", "th"}:
            self.line += " "
        self.open_tags.pop()
        if tag in {"ul", "ol"}:
            self.bullets.pop()
            self._end_line(gap=True)
        elif tag == "li":
            self.pending_bullet = ""
        if name is not None:
            # The opening tag already counted this one.
            self.html.append(f"</{name}>")
        return tag

    def _close_link(self) -> None:
        url, start = self.links.pop()
        if start is None:
            # The link goes around whole blocks, whose text is already written.
            self.line += f" ({url})" if url else ""
            return
        label = self.line[start:].strip()
        if url and label and url not in (label, f"mailto:{label}", f"tel:{label}"):
            self.line += f" ({url})"
            if label.startswith("["):
                # One image of a gallery per line.
                self._end_line()

    def handle_data(self, data: str) -> None:
        if self.truncated or self.dropping is not None:
            return
        if not self._in_pre():
            data = re.sub(r"\s+", " ", data)
        if self._write(escape(data)):
            self.line += data

    def result(self) -> MailContent:
        self.close()
        while self.open_tags:
            self._close_last()
        self._end_line()
        return MailContent(
            html=_tidy("".join(self.html)), text="\n".join(self.lines).strip("\n"), truncated=self.truncated
        )


_PRE = re.compile(r"(<pre\b.*?</pre>)", re.DOTALL)
_SPACE_AROUND_BLOCKS = re.compile(
    r"\s*(</?(?:blockquote|d[dlt]|div|h[1-6r]|li|[ou]l|p|table|tbody|td|th|thead|tr)\b[^>]*>)\s*"
)
_SPACE_IN_IMAGE_LINK = re.compile(r"(?<=>)\s+(?=<img\b)|(?<=>)\s+(?=</a>)")
_EMPTY_BLOCK = re.compile(r"<(div|li|p|ul)>\s*</\1>")
_BLOCK_END = re.compile(r"(</(?:blockquote|div|h[1-6]|li|[ou]l|p|tr)>|<hr>)")


def _tidy(html: str) -> str:
    """Remove the space and the empty wrappers the page templates leave behind; code stays as it is."""
    parts = _PRE.split(html)
    for index in range(0, len(parts), 2):
        part = _SPACE_AROUND_BLOCKS.sub(r"\1", _SPACE_IN_IMAGE_LINK.sub("", parts[index]))
        shorter = _EMPTY_BLOCK.sub("", part)
        while shorter != part:
            part, shorter = shorter, _EMPTY_BLOCK.sub("", shorter)
        # Mail servers limit the length of a line.
        parts[index] = _BLOCK_END.sub(r"\1\n", part)
    return "".join(parts)


def html_to_mail_content(html: str, *, base_url: str, max_bytes: int | None = None) -> MailContent:
    parser = _MailContent(base_url, max_bytes)
    parser.feed(html)
    return parser.result()


def render_mail_content(post: Post, site: Site) -> MailContent:
    """Render the whole post for a mail; the active language decides the few added words."""
    html = render_post_description(
        post,
        request=_SiteRequest(site, post.get_url() or "/"),
        render_detail=True,
        escape_html=False,
        remove_newlines=False,
    )
    return html_to_mail_content(html, base_url=post.full_url, max_bytes=MAX_CONTENT_BYTES)
